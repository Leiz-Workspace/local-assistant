"""ADR-207 §7.2: post-turn extraction, the debounced summary and the change feed."""

import asyncio
import json
import logging
from uuid import uuid4

import pytest
import pytest_asyncio

from apps.harness.inference import IncompleteCompletion
from apps.harness.memory_jobs import (
    FEED_SIZE,
    MAX_TRIES,
    MAX_WAITERS,
    QUEUE_SIZE,
    MemoryJobs,
)
from apps.harness.service import HarnessError, PreemptibleAdmission
from src.application.services.harness_memory import HarnessMemoryStore
from src.application.services.memory_extractor import MAX_OUTPUT_TOKENS
from src.application.services.memory_policy import CompletedTurn
from src.application.services.memory_summary import SUMMARY_SCHEMA


def output(add=(), update=(), delete=()):
    return json.dumps(
        {"add": list(add), "update": list(update), "delete": list(delete)}
    )


NAME = output([{"kind": "about_user", "text": "Tên là Leiz."}])
NOTHING = output()


class Blocked:
    """A plan reply that never arrives until cancelled; records the cancellation."""

    def __init__(self):
        self.started = asyncio.Event()
        self.cancelled = 0

    async def __call__(self):
        self.started.set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            self.cancelled += 1
            raise


class FakeInference:
    """Says of every part of a message that it tells something, unless ``part`` says else."""

    def __init__(self, replies=()):
        self.replies, self.calls, self.report = list(replies), [], {}
        self.part, self.asked = "about_user", []
        # What it says of a wish about the answer, or the error of that question.
        self.holds = "always"
        # The note it writes behind a saved entry, and the questions for one (ADR-262).
        self.note, self.noted, self.use = note(""), [], ""
        # Which parts are about one thing; each stands alone with no answer.
        self.groups = {}

    async def plan(self, messages, *, schema, max_output_tokens=None, **options):
        if "apply" in schema["properties"]:
            return json.dumps({"apply": self.use}), {}
        if "details" in schema["properties"]:
            self.noted.append(messages[0]["content"])
            reply = self.note
            if callable(reply):
                reply = await reply()
            if isinstance(reply, BaseException):
                raise reply
            return reply, {}
        if "1" in schema["properties"]:
            self.asked.append(messages[0]["content"])
            if "about" in schema["properties"]["1"].get("properties", ()):
                if isinstance(self.groups, BaseException):
                    raise self.groups
                return json.dumps(self.groups), {}
            if schema["properties"]["1"]["type"] == "object":
                if isinstance(self.holds, BaseException):
                    raise self.holds
                row = {"wish": "x", "lasting": "x", "holds": self.holds}
                return json.dumps(dict.fromkeys(schema["properties"], row)), {}
            answer = {number: self.part for number in schema["properties"]}
            return json.dumps(answer), dict(self.report)
        self.calls.append(
            dict(messages=messages, schema=schema, tokens=max_output_tokens, **options)
        )
        reply = self.replies.pop(0)
        if callable(reply):
            reply = await reply()
        if isinstance(reply, BaseException):
            raise reply
        return reply, dict(self.report)


class Service:
    def __init__(self, replies=()):
        self.admission = PreemptibleAdmission()
        self.inference = FakeInference(replies)
        self.profile = "core"


@pytest_asyncio.fixture
async def setup(tmp_path):
    made = []

    def build(replies=(), **options):
        service = Service(replies)
        store = HarnessMemoryStore(tmp_path / f"state{len(made)}")
        options.setdefault("quiet_seconds", 0)
        options.setdefault("summary_delay", 60)
        options.setdefault("summary_min_interval", 0)
        jobs = MemoryJobs(service, store, **options)
        store.on_change = jobs.entries_changed
        made.append(jobs)
        return jobs, service, store

    yield build
    for jobs in made:
        await jobs.close()


def turn(owner, text="Tôi tên là Leiz nhé", **extra):
    values = dict(
        owner=owner,
        conversation_id=uuid4(),
        turn_id=uuid4(),
        user_text=text,
        previous_user_text="",
        tainted=False,
        explicit=False,
        agent_saved=False,
    )
    values.update(extra)
    return CompletedTurn(**values)


async def terminal(jobs, owner, turn_id, timeout=3.0):
    """Collect feed events until the extraction event of this turn."""
    cursor, seen = 0, []
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        result = await jobs.changes(owner, cursor, 0.5, None)
        cursor = result["cursor"]
        seen.extend(result["events"])
        if any(
            item["type"] == "extraction" and item["turn_id"] == str(turn_id)
            for item in seen
        ):
            return seen
    raise AssertionError(f"no terminal event: {seen}")


async def eventually(predicate, timeout=3.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() > deadline:
            raise AssertionError("condition not reached")
        await asyncio.sleep(0.01)


# --- extraction ---------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_turn_is_saved_on_its_own_with_an_undoable_event(setup, caplog):
    caplog.set_level(logging.DEBUG)
    jobs, service, store = setup([NAME])
    owner = uuid4()
    item = turn(owner)
    assert jobs.turn_completed(item) is None
    events = await terminal(jobs, owner, item.turn_id)
    saved, done = events
    assert saved["type"] == "saved" and saved["origin"] == "auto"
    assert saved["undoable"] is True and saved["turn_id"] == str(item.turn_id)
    assert saved["ops"] == [
        {
            "op": "add",
            "entry_id": saved["ops"][0]["entry_id"],
            "kind": "about_user",
            "text": "Tên là Leiz.",
        }
    ]
    assert (done["type"], done["state"], done["code"]) == ("extraction", "saved", None)
    (entry,) = store.view(owner).entries
    assert entry["origin"] == "auto"
    assert entry["source"] == {
        "conversation_id": str(item.conversation_id),
        "turn_id": str(item.turn_id),
    }
    (call,) = service.inference.calls
    # Fast plan bounds; no memory, instructions or clock reach the extractor.
    assert call["tokens"] == MAX_OUTPUT_TOKENS
    assert set(call) == {"messages", "schema", "tokens"}
    assert call["schema"]["required"] == ["add", "update", "delete"]
    assert "Tôi tên là Leiz nhé" in call["messages"][1]["content"]
    # Audit lines carry counts, never the memory or user text.
    assert "Leiz" not in caplog.text
    assert "memory_extraction_done" in caplog.text


def note(text):
    return json.dumps(dict(request="", reason="no", why="", details=text))


@pytest.mark.asyncio
async def test_what_a_turn_saves_gets_its_note_after_the_chip(setup, caplog):
    caplog.set_level(logging.DEBUG)
    jobs, service, store = setup([NAME])
    hold = Blocked()
    service.inference.note = hold
    item = turn(
        uuid4(), "Tôi tên là Leiz nhé, ở nhà gọi là Bo", previous_user_text="Chào"
    )
    jobs.turn_completed(item)
    # The chip and the end of the extraction do not wait for the note.
    await terminal(jobs, item.owner, item.turn_id)
    await asyncio.wait_for(hold.started.wait(), 3)
    assert jobs.writing(item.owner) and not jobs.writing(uuid4())
    assert store.view(item.owner).entries[0]["body"] == ""
    # A message of the user stops it, and it is written once the slot is free again.
    service.inference.note = note("Ở nhà gọi là Bo.")
    await service.admission.acquire()
    service.admission.release()
    assert hold.cancelled == 1
    await eventually(lambda: not jobs.writing(item.owner))
    (entry,) = store.view(item.owner).entries
    assert entry["body"] == "Ở nhà gọi là Bo." and entry["rev"] == 1
    assert len(service.inference.calls) == 1 and len(service.inference.noted) == 2
    asked = service.inference.noted[-1]
    assert "Tên là Leiz." in asked and "gọi là Bo" in asked and "Chào" in asked
    assert "gọi là Bo" not in caplog.text


@pytest.mark.asyncio
async def test_a_message_that_tells_many_things_loses_none_of_them(setup, caplog):
    """Seven facts on the exam and the dog were three lines; the date and the dog were gone."""
    caplog.set_level(logging.DEBUG)
    places = {
        "1": {"state": "new", "kind": "project", "text": "Đang ôn IELTS."},
        "2": {"state": "new", "kind": "about_user", "text": "Nuôi chó tên Đốm."},
    }
    jobs, service, store = setup(
        [json.dumps({"add": places, "update": [], "delete": []})]
    )
    rows = {"1": "new", "2": "1", "3": "new", "4": "3"}
    service.inference.groups = {
        key: {"about": "x", "with": of} for key, of in rows.items()
    }
    said = "Mình đang ôn IELTS, thi ngày 14/3, mình nuôi chó tên Đốm, sợ tiếng sấm"
    item = turn(uuid4(), said)
    jobs.turn_completed(item)
    await terminal(jobs, item.owner, item.turn_id)
    await eventually(lambda: not jobs.writing(item.owner))
    notes = {row["text"]: row["body"] for row in store.view(item.owner).entries}
    assert notes == {
        "Đang ôn IELTS.": "Người dùng kể: “thi ngày 14/3”.",
        "Nuôi chó tên Đốm.": "Người dùng kể: “sợ tiếng sấm”.",
    }
    first, second = service.inference.noted
    assert "Đốm" not in first and "IELTS" not in second
    assert "Đốm" not in caplog.text


@pytest.mark.asyncio
async def test_a_grouping_that_fails_saves_every_part(setup):
    jobs, service, store = setup([NAME])
    service.inference.groups = RuntimeError("down")
    item = turn(uuid4(), "Tôi tên là Leiz nhé, ở nhà gọi là Bo")
    jobs.turn_completed(item)
    await terminal(jobs, item.owner, item.turn_id)
    assert [row["text"] for row in store.view(item.owner).entries] == ["Tên là Leiz."]


@pytest.mark.asyncio
async def test_a_note_follows_the_text_it_belongs_to(setup):
    jobs, service, store = setup()
    owner = uuid4()
    store.apply(
        owner,
        [{"op": "add", "kind": "project", "text": "Đang làm backend bằng Go."}],
        origin="auto",
    )
    (old,) = store.view(owner).entries
    store.set_note(owner, old["id"], 1, "Có 3 dịch vụ.")
    changed = {"id": "e1", "kind": "project", "text": "Đang làm backend bằng Rust."}
    service.inference.replies = [output(update=[changed])]
    service.inference.note = note("Có 3 dịch vụ.")
    item = turn(owner, "Mình không còn làm backend bằng Go nữa, giờ làm Rust")
    jobs.turn_completed(item)
    await terminal(jobs, owner, item.turn_id)
    await eventually(lambda: not jobs.writing(owner))
    (entry,) = store.view(owner).entries
    assert (entry["text"], entry["body"]) == (changed["text"], "Có 3 dịch vụ.")
    assert "earlier_note" in service.inference.noted[0]


@pytest.mark.asyncio
async def test_what_the_agent_saved_gets_a_note_and_a_failed_one_costs_nothing(setup):
    jobs, service, store = setup([NOTHING, NAME])
    item = turn(uuid4(), explicit=True)
    source = {"conversation_id": item.conversation_id, "turn_id": item.turn_id}
    store.add(
        item.owner, "Tên là Leiz.", "about_user", origin="explicit", source=source
    )
    service.inference.note = note("Mới dùng Aevra.")
    jobs.turn_completed(item)
    await terminal(jobs, item.owner, item.turn_id)
    await eventually(lambda: not jobs.writing(item.owner))
    assert len(service.inference.noted) == 1
    service.inference.note = RuntimeError("down")
    other = turn(uuid4())
    jobs.turn_completed(other)
    events = await terminal(jobs, other.owner, other.turn_id)
    await eventually(lambda: not jobs.writing(other.owner))
    assert events[-1]["state"] == "saved"
    assert store.view(other.owner).entries[0]["body"] == ""


@pytest.mark.asyncio
async def test_an_explicit_request_is_saved_with_origin_explicit(setup):
    jobs, _, store = setup([NAME])
    owner = uuid4()
    item = turn(owner, "Nhớ giúp mình: mình tên là Leiz", explicit=True)
    jobs.turn_completed(item)
    saved = (await terminal(jobs, owner, item.turn_id))[0]
    assert saved["origin"] == "explicit"
    assert store.view(owner).entries[0]["origin"] == "explicit"


@pytest.mark.asyncio
async def test_a_turn_with_a_file_saves_what_the_user_typed(setup):
    """ADR-255: the extractor never reads the file, so no card asks for the user's own words."""
    jobs, _, store = setup([NAME])
    owner = uuid4()
    item = turn(owner, tainted=True)
    jobs.turn_completed(item)
    saved, done = await terminal(jobs, owner, item.turn_id)
    assert (saved["type"], done["state"]) == ("saved", "saved")
    view = store.view(owner)
    assert [entry["text"] for entry in view.entries] == ["Tên là Leiz."]
    assert view.proposals == ()


@pytest.mark.asyncio
async def test_a_message_that_tells_nothing_costs_one_short_question(setup):
    jobs, service, store = setup([NAME])
    service.inference.part = "request"
    owner = uuid4()
    item = turn(owner, "Soạn giúp mình thông báo họp tổ dân phố")
    jobs.turn_completed(item)
    (done,) = await terminal(jobs, owner, item.turn_id)
    assert (done["state"], done["code"]) == ("none", None)
    assert (len(service.inference.asked), service.inference.calls) == (1, [])
    assert store.view(owner).entries == ()


ENGLISH = output([{"kind": "preference", "text": "Trả lời bằng tiếng Anh."}])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("holds", "explicit", "saved"),
    [
        ("always", False, True),
        ("this_answer", False, False),
        # Who asks to remember it is not asked about again.
        ("this_answer", True, True),
        # A wish nobody confirmed is not kept.
        (RuntimeError("x"), False, False),
        (IncompleteCompletion("INCOMPLETE", "{"), False, False),
    ],
)
async def test_a_wish_for_one_answer_is_not_remembered(setup, holds, explicit, saved):
    """ "trả lời bằng tiếng Anh nhé" beside a question stayed for good (live 2027-01-02)."""
    jobs, service, store = setup([ENGLISH])
    service.inference.part, service.inference.holds = "from_now_on", holds
    owner = uuid4()
    item = turn(owner, "Trả lời bằng tiếng Anh nhé", explicit=explicit)
    jobs.turn_completed(item)
    state = (await terminal(jobs, owner, item.turn_id))[-1]["state"]
    assert state == ("saved" if saved else "none")
    assert len(store.view(owner).entries) == len(service.inference.calls) == saved


@pytest.mark.asyncio
async def test_other_messages_are_not_asked_how_long_they_hold(setup):
    jobs, service, store = setup([NAME])
    service.inference.holds = RuntimeError("asked")
    owner = uuid4()
    item = turn(owner)
    jobs.turn_completed(item)
    assert (await terminal(jobs, owner, item.turn_id))[-1]["state"] == "saved"
    assert len(service.inference.asked) == 1


@pytest.mark.asyncio
async def test_forgetting_and_an_explicit_request_need_no_told_part(setup):
    """The question on the parts may miss; a plain order to forget or to remember stands."""
    jobs, service, store = setup([output(delete=["e1"]), NAME])
    service.inference.part = "request"
    owner = uuid4()
    store.add(owner, "Nuôi một con mèo tên Mun.", "about_user", origin="auto")
    item = turn(owner, "Quên chuyện con mèo Mun đi nhé")
    jobs.turn_completed(item)
    assert (await terminal(jobs, owner, item.turn_id))[-1]["state"] == "saved"
    assert store.view(owner).entries == ()
    item = turn(owner, "Nhớ giúp mình: mình tên là Leiz", explicit=True)
    jobs.turn_completed(item)
    assert (await terminal(jobs, owner, item.turn_id))[-1]["state"] == "saved"
    assert [row["text"] for row in store.view(owner).entries] == ["Tên là Leiz."]


@pytest.mark.asyncio
async def test_auto_save_off_skips_unless_the_user_asked(setup):
    jobs, service, store = setup([NAME])
    owner = uuid4()
    store.set_settings(owner, auto_save=False)
    item = turn(owner)
    jobs.turn_completed(item)
    (event,) = await terminal(jobs, owner, item.turn_id)
    assert (event["state"], event["code"]) == ("disabled", "auto_save_off")
    assert service.inference.calls == []
    asked = turn(owner, "Hãy nhớ mình tên là Leiz", explicit=True)
    jobs.turn_completed(asked)
    events = await terminal(jobs, owner, asked.turn_id)
    assert events[-1]["state"] == "saved"
    assert store.view(owner).entries[0]["origin"] == "explicit"


@pytest.mark.asyncio
async def test_a_standing_instruction_runs_with_auto_save_off_and_a_lookalike_does_not(
    setup,
):
    """ADR-207 Amendment 2026-12-17: the owner's "Nhớ phải ..." is explicit (routes.py sets
    explicit=memory_intent(text)); "Nhớ tự nhiên quá" is not, so auto_save=False holds."""
    from src.application.services.creation_intent import memory_intent

    rule = "Phải tự phân tích để chọn dùng skill."
    jobs, service, store = setup([output([{"kind": "preference", "text": rule}])])
    owner = uuid4()
    store.set_settings(owner, auto_save=False)
    lookalike = "Nhớ tự nhiên quá"
    skipped = turn(owner, lookalike, explicit=memory_intent(lookalike))
    assert skipped.explicit is False
    jobs.turn_completed(skipped)
    (event,) = await terminal(jobs, owner, skipped.turn_id)
    assert (event["state"], event["code"]) == ("disabled", "auto_save_off")
    assert service.inference.calls == []
    standing = (
        "Nhớ phải tự phân tích để chọn dùng skill gì chứ không để tôi tự gọi skill"
    )
    asked = turn(owner, standing, explicit=memory_intent(standing))
    assert asked.explicit is True
    jobs.turn_completed(asked)
    events = await terminal(jobs, owner, asked.turn_id)
    assert len(service.inference.calls) == 1
    assert events[-1]["state"] == "saved"
    assert store.view(owner).entries[0]["origin"] == "explicit"


@pytest.mark.asyncio
async def test_auto_save_turned_off_while_queued_is_honoured(setup):
    jobs, service, store = setup([NAME])
    owner = uuid4()
    await service.admission.acquire()
    item = turn(owner)
    jobs.turn_completed(item)
    store.set_settings(owner, auto_save=False)
    service.admission.release()
    events = await terminal(jobs, owner, item.turn_id)
    assert events[-1]["state"] == "disabled"
    assert service.inference.calls == []


@pytest.mark.asyncio
async def test_a_short_message_without_a_cue_is_not_sent(setup):
    jobs, service, _ = setup([NAME])
    owner = uuid4()
    item = turn(owner, "cảm ơn nhé")
    jobs.turn_completed(item)
    (event,) = await terminal(jobs, owner, item.turn_id)
    assert (event["state"], event["code"]) == ("skipped", "gate")
    assert service.inference.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reply, code",
    [
        ("not json", "invalid_output"),
        (json.dumps({"add": []}), "invalid_output"),
        (output([{"kind": "fact", "text": "x" * 301}]), "invalid_output"),
        (IncompleteCompletion("INCOMPLETE", '{"add":['), "incomplete"),
        (RuntimeError("gateway down"), "extraction_failed"),
    ],
)
async def test_malformed_or_failed_output_saves_nothing(setup, reply, code):
    jobs, _, store = setup([reply])
    owner = uuid4()
    item = turn(owner)
    jobs.turn_completed(item)
    (event,) = await terminal(jobs, owner, item.turn_id)
    assert (event["state"], event["code"]) == ("failed", code)
    assert store.view(owner).entries == ()


@pytest.mark.asyncio
async def test_a_call_past_its_bound_times_out(setup):
    blocked = Blocked()
    jobs, service, store = setup([blocked], call_seconds=0.05)
    owner = uuid4()
    item = turn(owner)
    jobs.turn_completed(item)
    (event,) = await terminal(jobs, owner, item.turn_id)
    assert (event["state"], event["code"]) == ("failed", "timeout")
    assert blocked.cancelled == 1 and not service.admission.locked()
    async with service.admission.background():
        pass


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text, reply, code",
    [
        (
            "Mật khẩu wifi của tôi là hunter2-xyz",
            output([{"kind": "fact", "text": "Mật khẩu wifi là hunter2-xyz"}]),
            "secret_filtered",
        ),
        (
            "Tôi tên là Leiz nhé",
            output([{"kind": "fact", "text": "Sống ở Đà Nẵng."}]),
            "ungrounded",
        ),
        ("Tôi tên là Leiz nhé", NOTHING, None),
    ],
)
async def test_filtered_operations_end_as_none(setup, text, reply, code):
    jobs, _, store = setup([reply])
    owner = uuid4()
    item = turn(owner, text)
    jobs.turn_completed(item)
    (event,) = await terminal(jobs, owner, item.turn_id)
    assert (event["state"], event["code"]) == ("none", code)
    assert store.view(owner).entries == ()


@pytest.mark.asyncio
async def test_a_known_fact_is_a_duplicate(setup):
    jobs, _, store = setup([NAME])
    owner = uuid4()
    store.add(owner, "Tên là Leiz", "about_user", origin="owner_edit")
    item = turn(owner)
    jobs.turn_completed(item)
    (event,) = await terminal(jobs, owner, item.turn_id)
    assert (event["state"], event["code"]) == ("none", "duplicate")
    assert len(store.view(owner).entries) == 1


@pytest.mark.asyncio
async def test_owner_entries_are_offered_but_not_editable(setup):
    jobs, service, store = setup([NOTHING])
    owner = uuid4()
    store.add(owner, "Tên là Leiz", "about_user", origin="owner_edit")
    item = turn(owner, "Thật ra tôi tên là Long")
    jobs.turn_completed(item)
    await terminal(jobs, owner, item.turn_id)
    (call,) = service.inference.calls
    assert "e1 (about_user) Tên là Leiz" in call["messages"][1]["content"]
    assert call["schema"]["properties"]["update"] == {"type": "array", "maxItems": 0}


@pytest.mark.asyncio
async def test_an_auto_entry_can_be_corrected(setup):
    jobs, _, store = setup(
        [output(update=[{"id": "e1", "text": "Tên là Long.", "kind": "about_user"}])]
    )
    owner = uuid4()
    store.add(owner, "Tên là Leiz", "about_user", origin="auto")
    item = turn(owner, "Thật ra tôi tên là Long")
    jobs.turn_completed(item)
    saved, _ = await terminal(jobs, owner, item.turn_id)
    assert (
        saved["ops"][0]["op"] == "update" and saved["ops"][0]["text"] == "Tên là Long."
    )
    (entry,) = store.view(owner).entries
    assert (entry["text"], entry["rev"]) == ("Tên là Long.", 2)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "part, saved, message, written, kept",
    [
        (
            "to_forget",
            "Sống ở Hà Nội.",
            "Mình không ở Hà Nội nữa mà chuyển vào Đà Nẵng rồi",
            "Sống ở Đà Nẵng.",
            "Sống ở Đà Nẵng.",
        ),
        (
            "about_user",
            "Dị ứng tôm và đậu phộng.",
            "minh di ung ca sua nua",
            "Dị ứng tôm, đậu phộng và sữa.",
            "Dị ứng tôm và đậu phộng. Sau đó người dùng nói: “minh di ung ca sua nua”",
        ),
    ],
    ids=["no-longer-true", "typed-without-accents"],
)
async def test_a_saved_entry_follows_what_changed(
    setup, part, saved, message, written, kept
):
    row = {"id": "e1", "text": written, "kind": "about_user"}
    jobs, service, store = setup([output(update=[row])])
    service.inference.part = part
    owner = uuid4()
    store.add(owner, saved, "about_user", origin="auto")
    item = turn(owner, message)
    jobs.turn_completed(item)
    assert (await terminal(jobs, owner, item.turn_id))[-1]["state"] == "saved"
    assert [row["text"] for row in store.view(owner).entries] == [kept]


# --- contention with the single CORE slot -------------------------------------------------------


@pytest.mark.asyncio
async def test_a_foreground_request_preempts_and_the_job_is_retried(setup):
    blocked = Blocked()
    jobs, service, store = setup([blocked, NAME])
    owner = uuid4()
    item = turn(owner)
    jobs.turn_completed(item)
    await blocked.started.wait()
    loop = asyncio.get_running_loop()
    began = loop.time()
    await service.admission.acquire()
    # The chat turn waits only for the cancellation, never for the extraction.
    assert loop.time() - began < 0.5
    assert blocked.cancelled == 1
    await asyncio.sleep(0.05)
    assert len(service.inference.calls) == 1
    service.admission.release()
    events = await terminal(jobs, owner, item.turn_id)
    assert [event["type"] for event in events] == ["saved", "extraction"]
    assert len(service.inference.calls) == 2
    assert len(store.view(owner).entries) == 1


async def interrupt(service, blocked):
    """Let one chat turn arrive while ``blocked`` runs, and measure how long it waits."""
    loop = asyncio.get_running_loop()
    await asyncio.wait_for(blocked.started.wait(), 3)
    began = loop.time()
    await service.admission.acquire()
    waited = loop.time() - began
    service.admission.release()
    return waited


@pytest.mark.asyncio
async def test_a_job_cancelled_four_times_is_still_saved(setup, caplog):
    """Quick messages in a row used to lose the fact on the second one."""
    caplog.set_level(logging.INFO)
    blocks = [Blocked() for _ in range(MAX_TRIES - 1)]
    jobs, service, store = setup([*blocks, NAME])
    owner = uuid4()
    item = turn(owner)
    jobs.turn_completed(item)
    for blocked in blocks:
        assert await interrupt(service, blocked) < 0.5
    events = await terminal(jobs, owner, item.turn_id)
    assert [event["type"] for event in events] == ["saved", "extraction"]
    assert len(service.inference.calls) == MAX_TRIES
    assert len(store.view(owner).entries) == 1
    assert "code=preempted" not in caplog.text


@pytest.mark.asyncio
async def test_the_last_try_cancelled_ends_the_job(setup, caplog):
    caplog.set_level(logging.INFO)
    blocks = [Blocked() for _ in range(MAX_TRIES)]
    jobs, service, store = setup([*blocks, NAME])
    owner = uuid4()
    item = turn(owner)
    jobs.turn_completed(item)
    for blocked in blocks:
        await interrupt(service, blocked)
    (event,) = await terminal(jobs, owner, item.turn_id)
    assert (event["state"], event["code"]) == ("cancelled", "preempted")
    await asyncio.sleep(0.05)
    assert len(service.inference.calls) == MAX_TRIES and not jobs.pending()
    assert store.view(owner).entries == ()
    assert f"code=preempted tries={MAX_TRIES}" in caplog.text


@pytest.mark.asyncio
async def test_a_slot_held_for_long_does_not_cost_the_fact(setup):
    """A clip can hold the slot for a quarter of an hour (2026-12-28)."""
    blocked = Blocked()
    jobs, service, store = setup([blocked, NAME])
    owner = uuid4()
    item = turn(owner)
    jobs.turn_completed(item)
    await blocked.started.wait()
    await service.admission.acquire()
    await asyncio.sleep(0.15)
    service.admission.release()
    events = await terminal(jobs, owner, item.turn_id)
    assert events[-1]["state"] == "saved" and len(service.inference.calls) == 2
    assert len(store.view(owner).entries) == 1


@pytest.mark.asyncio
async def test_a_retry_never_goes_before_a_waiting_chat_turn(setup):
    blocked = Blocked()
    jobs, service, _ = setup([blocked, NAME])
    owner = uuid4()
    item = turn(owner)
    jobs.turn_completed(item)
    await blocked.started.wait()
    await service.admission.acquire()
    chats = [asyncio.create_task(service.admission.acquire()) for _ in range(3)]
    for chat in chats:
        await asyncio.sleep(0.02)
        service.admission.release()
        await asyncio.wait_for(chat, 1)
        assert len(service.inference.calls) == 1
    service.admission.release()
    events = await terminal(jobs, owner, item.turn_id)
    assert events[-1]["state"] == "saved"


@pytest.mark.asyncio
async def test_an_extraction_goes_before_background_work_that_waited_longer(setup):
    jobs, service, _ = setup([NOTHING])
    owner, admission, calls_before = uuid4(), service.admission, []

    async def other():
        await admission.wait_turn("pages")
        async with admission.background():
            calls_before.append(len(service.inference.calls))

    await admission.acquire()
    page = asyncio.create_task(other())
    await eventually(lambda: ["pages"] in admission._waiting)
    item = turn(owner)
    jobs.turn_completed(item)
    await eventually(lambda: ["memory"] in admission._waiting)
    admission.release()
    await terminal(jobs, owner, item.turn_id)
    await page
    assert calls_before == [1]


@pytest.mark.asyncio
async def test_closing_drops_a_job_that_waits_for_its_next_try(setup):
    blocked = Blocked()
    jobs, service, store = setup([blocked, NAME])
    owner = uuid4()
    jobs.turn_completed(turn(owner))
    await blocked.started.wait()
    await service.admission.acquire()
    await asyncio.sleep(0.02)
    await jobs.close()
    service.admission.release()
    await asyncio.sleep(0.05)
    assert len(service.inference.calls) == 1 and store.view(owner).entries == ()


@pytest.mark.asyncio
async def test_a_paused_core_does_not_freeze_the_app(setup, monkeypatch):
    """A job waiting while the host pauses CORE with the slot free leaves the loop to others."""
    monkeypatch.setattr("apps.harness.service.PAUSED_WAIT_SECONDS", 0.01)
    jobs, service, _ = setup([NAME])
    paused = [object()]
    # Bounded, so a loop that never suspends fails here instead of hanging the test run.
    asked = []

    def gate():
        asked.append(1)
        return paused[0] if paused and len(asked) < 5000 else None

    service.admission.pause_gate = gate
    owner = uuid4()
    item = turn(owner)
    jobs.turn_completed(item)
    await asyncio.sleep(0.1)
    assert 1 <= len(asked) < 100 and service.inference.calls == []
    paused.clear()
    events = await terminal(jobs, owner, item.turn_id)
    assert events[-1]["state"] == "saved"


@pytest.mark.asyncio
async def test_the_audit_lines_carry_codes_and_counts_but_no_text(setup, caplog):
    caplog.set_level(logging.INFO)
    jobs, service, _ = setup([NOTHING, output([{"kind": "fact", "text": "Ngựa vằn"}])])
    service.inference.report = {"output_tokens": 22}
    owner = uuid4()
    short, nothing, ungrounded = turn(owner, "cảm ơn nhé"), turn(owner), turn(owner)
    jobs.turn_completed(short)
    assert f"memory_extraction_skipped owner_id={owner} code=gate" in caplog.text
    jobs.turn_completed(nothing)
    await terminal(jobs, owner, nothing.turn_id)
    assert "state=none code=None output_tokens=22 said=1 added=0" in caplog.text
    service.inference.report = {}
    jobs.turn_completed(ungrounded)
    await terminal(jobs, owner, ungrounded.turn_id)
    assert "state=none code=ungrounded output_tokens=-1 said=1 added=0" in caplog.text
    for text in ("cảm ơn", "Leiz", "Ngựa"):
        assert text not in caplog.text


@pytest.mark.asyncio
async def test_a_full_queue_keeps_the_newest_turns(setup):
    jobs, service, store = setup([NOTHING] * QUEUE_SIZE)
    owner = uuid4()
    await service.admission.acquire()
    turns = [
        turn(owner, f"Tôi đang làm dự án số {index}") for index in range(QUEUE_SIZE + 1)
    ]
    for item in turns:
        jobs.turn_completed(item)
    dropped = await terminal(jobs, owner, turns[0].turn_id)
    assert (dropped[-1]["state"], dropped[-1]["code"]) == ("cancelled", "queue_full")
    assert service.inference.calls == []
    service.admission.release()
    await terminal(jobs, owner, turns[-1].turn_id)
    assert len(service.inference.calls) == QUEUE_SIZE


@pytest.mark.asyncio
async def test_close_cancels_a_running_extraction_and_publishes_nothing(setup):
    blocked = Blocked()
    jobs, service, store = setup([blocked])
    owner = uuid4()
    jobs.turn_completed(turn(owner))
    await blocked.started.wait()
    before = (await jobs.changes(owner, 0, 0, None))["cursor"]
    await jobs.close()
    assert blocked.cancelled == 1
    assert (await jobs.changes(owner, 0, 0, None))["cursor"] == before
    assert not service.admission.locked()
    # After close nothing is scheduled.
    jobs.turn_completed(turn(owner))
    await asyncio.sleep(0.05)
    assert len(service.inference.calls) == 1


@pytest.mark.asyncio
async def test_queued_jobs_are_dropped_on_close(setup):
    jobs, service, _ = setup([NAME])
    owner = uuid4()
    await service.admission.acquire()
    jobs.turn_completed(turn(owner))
    await jobs.close()
    service.admission.release()
    await asyncio.sleep(0.05)
    assert service.inference.calls == []


# --- summary ------------------------------------------------------------------------------------


def summary_reply(text="Về bạn:\n- Tên là Leiz"):
    return json.dumps({"summary": text})


def fill(store, owner, count=3):
    for index in range(count):
        store.add(owner, f"Ghi chú số {index} về dự án", "fact", origin="owner_edit")


@pytest.mark.asyncio
async def test_the_summary_follows_changes_after_the_delay(setup):
    jobs, service, store = setup([summary_reply()], summary_delay=0.02)
    owner = uuid4()
    fill(store, owner)
    assert jobs.summary_state(owner) == "queued"
    await eventually(lambda: store.view(owner).summary["text"])
    view = store.view(owner)
    assert view.summary["text"] == "Về bạn:\n- Tên là Leiz"
    assert view.stale is False
    await eventually(lambda: jobs.summary_state(owner) == "idle")
    (call,) = service.inference.calls
    assert call["schema"] == SUMMARY_SCHEMA and call["tokens"] == 768
    assert "Ghi chú số 2" in call["messages"][1]["content"]


@pytest.mark.usefixtures("text_only_unrestricted")
@pytest.mark.asyncio
async def test_no_summary_runs_outside_the_core_profile(setup):
    # The regenerate route refuses non-core stacks; changes must not schedule one there either.
    jobs, service, store = setup([summary_reply()], summary_delay=0.01)
    service.profile = "unrestricted"
    owner = uuid4()
    fill(store, owner, 4)
    jobs.request_summary(owner)
    await asyncio.sleep(0.1)
    assert jobs.summary_state(owner) == "idle"
    assert service.inference.calls == []
    assert store.view(owner).summary["text"] == ""


@pytest.mark.asyncio
async def test_changes_in_a_burst_make_one_summary_call(setup):
    jobs, service, store = setup(
        [summary_reply()], summary_delay=0.05, summary_min_interval=60
    )
    owner = uuid4()
    fill(store, owner, 5)
    await eventually(lambda: store.view(owner).summary["text"])
    store.add(owner, "Một ghi chú mới hơn", "fact", origin="owner_edit")
    await asyncio.sleep(0.15)
    # The minimum interval holds the next call back.
    assert len(service.inference.calls) == 1
    assert jobs.summary_state(owner) == "queued"


@pytest.mark.asyncio
async def test_fewer_than_three_entries_clear_the_summary_without_a_call(setup):
    jobs, service, store = setup([summary_reply()], summary_delay=0.02)
    owner = uuid4()
    fill(store, owner)
    await eventually(lambda: store.view(owner).summary["text"])
    (first,) = store.view(owner).entries[:1]
    store.delete(owner, first["id"])
    await eventually(lambda: not store.view(owner).summary["text"])
    assert len(service.inference.calls) == 1


@pytest.mark.asyncio
async def test_a_secret_in_the_summary_keeps_the_old_one(setup):
    jobs, service, store = setup(
        [summary_reply(), summary_reply("- Mật khẩu là hunter2-xyz")],
        summary_delay=0.02,
    )
    owner = uuid4()
    fill(store, owner)
    await eventually(lambda: store.view(owner).summary["text"])
    store.add(owner, "Thêm một ghi chú nữa", "fact", origin="owner_edit")
    await eventually(lambda: jobs.summary_state(owner) == "failed")
    assert store.view(owner).summary["text"] == "Về bạn:\n- Tên là Leiz"
    assert store.view(owner).stale is True


@pytest.mark.asyncio
async def test_an_explicit_request_regenerates_a_current_summary(setup):
    jobs, service, store = setup([summary_reply(), summary_reply("- Bản mới")])
    owner = uuid4()
    fill(store, owner)
    jobs.request_summary(owner)
    await eventually(lambda: store.view(owner).summary["text"])
    jobs.request_summary(owner)
    await eventually(lambda: store.view(owner).summary["text"] == "- Bản mới")
    assert len(service.inference.calls) == 2


@pytest.mark.asyncio
async def test_the_summary_waits_for_a_queued_extraction(setup):
    jobs, service, store = setup([NOTHING, summary_reply()])
    owner = uuid4()
    fill(store, owner)
    await service.admission.acquire()
    jobs.request_summary(owner)
    item = turn(owner)
    jobs.turn_completed(item)
    service.admission.release()
    await terminal(jobs, owner, item.turn_id)
    await eventually(lambda: store.view(owner).summary["text"])
    first, second = service.inference.calls
    assert "add" in first["schema"]["properties"]
    assert second["schema"] == SUMMARY_SCHEMA


# --- the change feed ----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_feed_long_poll_wakes_on_publish(setup):
    jobs, _, _ = setup()
    owner = uuid4()
    waiter = asyncio.create_task(jobs.changes(owner, 0, 5, None))
    await asyncio.sleep(0.02)
    assert not waiter.done()
    published = jobs.publish(owner, {"type": "saved", "ops": []})
    result = await asyncio.wait_for(waiter, 1)
    assert result["events"] == [published] and published["seq"] == 1
    assert result["cursor"] == 1 and result["reset"] is False
    assert result["epoch"] == jobs.epoch


@pytest.mark.asyncio
async def test_the_feed_times_out_empty_and_owners_are_isolated(setup):
    jobs, _, _ = setup()
    owner, other = uuid4(), uuid4()
    jobs.publish(other, {"type": "saved", "ops": []})
    result = await jobs.changes(owner, 0, 0.05, None)
    assert result["events"] == [] and result["cursor"] == 0 and not result["reset"]


@pytest.mark.asyncio
async def test_a_stale_cursor_or_another_epoch_resets(setup):
    jobs, _, _ = setup()
    owner = uuid4()
    for _ in range(FEED_SIZE + 2):
        jobs.publish(owner, {"type": "saved", "ops": []})
    stale = await jobs.changes(owner, 0, 0, None)
    assert stale["reset"] is True and stale["events"] == []
    assert stale["cursor"] == FEED_SIZE + 2
    edge = await jobs.changes(owner, 2, 0, None)
    assert edge["reset"] is False and len(edge["events"]) == FEED_SIZE
    other_epoch = await jobs.changes(owner, stale["cursor"], 0, str(uuid4()))
    assert other_epoch["reset"] is True
    ahead = await jobs.changes(owner, stale["cursor"] + 5, 0, jobs.epoch)
    assert ahead["reset"] is True


@pytest.mark.asyncio
async def test_more_than_four_waiters_are_refused(setup):
    jobs, _, _ = setup()
    owner = uuid4()
    waiters = [
        asyncio.create_task(jobs.changes(owner, 0, 5, None)) for _ in range(MAX_WAITERS)
    ]
    await asyncio.sleep(0.02)
    with pytest.raises(HarnessError) as raised:
        await jobs.changes(owner, 0, 5, None)
    assert (raised.value.code, raised.value.status) == ("memory_feed_busy", 429)
    # Another owner is not limited by this owner's waiters.
    assert (await jobs.changes(uuid4(), 0, 0.01, None))["events"] == []
    await jobs.close()
    results = await asyncio.wait_for(asyncio.gather(*waiters), 1)
    assert all(result["events"] == [] for result in results)


# --- live CORE run 2026-12-08 -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_forget_request_deletes_the_entry_instead_of_saving_the_removal(setup):
    """'Quên chuyện con mèo đi' gave an update 'Đã xóa ... khỏi bộ nhớ.'; it is a delete."""
    meta = "Đã xóa thông tin về con mèo Mochi khỏi bộ nhớ."
    jobs, _, store = setup(
        [output(update=[{"id": "e1", "text": meta, "kind": "fact"}])]
    )
    owner = uuid4()
    store.add(owner, "Nuôi con mèo tên Mochi.", "fact", origin="auto")
    item = turn(owner, "Quên chuyện con mèo đi")
    jobs.turn_completed(item)
    saved, done = await terminal(jobs, owner, item.turn_id)
    assert saved["type"] == "saved" and done["state"] == "saved"
    assert [(op["op"], op["text"]) for op in saved["ops"]] == [
        ("delete", "Nuôi con mèo tên Mochi.")
    ]
    assert store.view(owner).entries == ()


@pytest.mark.asyncio
async def test_the_agent_texts_of_the_turn_dedupe_without_a_turn_id(setup):
    jobs, _, store = setup(
        [output([{"kind": "project", "text": "Đang viết CV để xin việc làm."}])]
    )
    owner = uuid4()
    item = turn(
        owner,
        "Mình đang viết CV để xin việc làm, nhớ giúp mình nhé",
        agent_texts=("Người dùng đang viết CV xin việc.",),
    )
    jobs.turn_completed(item)
    (done,) = await terminal(jobs, owner, item.turn_id)
    assert (done["state"], done["code"]) == ("none", "duplicate")
    assert store.view(owner).entries == ()


@pytest.mark.asyncio
async def test_an_entry_the_agent_saved_this_turn_dedupes_the_extractor(setup):
    jobs, _, store = setup(
        [output([{"kind": "project", "text": "Đang viết CV để xin việc làm."}])]
    )
    owner = uuid4()
    item = turn(owner, "Mình đang viết CV để xin việc làm, nhớ giúp mình nhé")
    store.add(
        owner,
        "Người dùng đang viết CV xin việc.",
        "project",
        origin="explicit",
        source={"conversation_id": item.conversation_id, "turn_id": item.turn_id},
    )
    jobs.turn_completed(item)
    (done,) = await terminal(jobs, owner, item.turn_id)
    assert (done["state"], done["code"]) == ("none", "duplicate")
    assert len(store.view(owner).entries) == 1


@pytest.mark.asyncio
async def test_the_summary_never_reads_a_memory_meta_entry(setup):
    jobs, service, store = setup([summary_reply()], summary_delay=0.02)
    owner = uuid4()
    fill(store, owner)
    store.add(
        owner, "Đã xóa thông tin về con mèo Mochi khỏi bộ nhớ.", "fact", origin="auto"
    )
    await eventually(lambda: store.view(owner).summary["text"])
    (call,) = service.inference.calls
    content = call["messages"][1]["content"]
    assert "Ghi chú số 2" in content and "bộ nhớ." not in content


@pytest.mark.asyncio
async def test_meta_entries_do_not_count_toward_a_summary(setup):
    jobs, service, store = setup([summary_reply()], summary_delay=0.02)
    owner = uuid4()
    fill(store, owner, 2)
    store.add(
        owner, "Đã xóa thông tin về con mèo Mochi khỏi bộ nhớ.", "fact", origin="auto"
    )
    jobs.request_summary(owner)
    await eventually(lambda: jobs.summary_state(owner) == "idle")
    assert service.inference.calls == []
    assert store.view(owner).summary["text"] == ""


@pytest.mark.asyncio
async def test_a_chat_turn_preempts_a_running_summary_at_once(setup):
    """Item 6: a user turn must never wait behind background memory work."""
    blocked = Blocked()
    jobs, service, store = setup([blocked, summary_reply()])
    owner = uuid4()
    fill(store, owner)
    jobs.request_summary(owner)
    await blocked.started.wait()
    assert service.admission.locked() is False
    loop = asyncio.get_running_loop()
    began = loop.time()
    async with asyncio.timeout(1):
        await service.admission.acquire()
    assert loop.time() - began < 0.5 and blocked.cancelled == 1
    await asyncio.sleep(0.05)
    assert jobs.summary_state(owner) == "queued"
    # Held by the chat turn: the summary does not start again until the slot is free.
    assert len(service.inference.calls) == 1
    service.admission.release()
    await eventually(lambda: store.view(owner).summary["text"])
    assert len(service.inference.calls) == 2


@pytest.mark.asyncio
async def test_back_to_back_turns_never_wait_for_the_extractor(setup):
    """Each new turn arrives while the previous turn's extraction runs; each gets the slot
    within the cancellation time and the extractions finish once the slot is free."""
    first, second = Blocked(), Blocked()
    jobs, service, store = setup([first, second, NAME, NOTHING], quiet_seconds=0)
    owner = uuid4()
    loop = asyncio.get_running_loop()
    items = [turn(owner), turn(owner, "Mình đang làm dự án Aevra")]
    for item, blocked in zip(items, (first, second)):
        jobs.turn_completed(item)
        await blocked.started.wait()
        began = loop.time()
        async with asyncio.timeout(1):
            async with service.admission:
                assert loop.time() - began < 0.5
                await asyncio.sleep(0.02)
    for item in items:
        await terminal(jobs, owner, item.turn_id)
    assert first.cancelled == 1 and second.cancelled == 1


# --- second live replay 2026-12-08 ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_untainted_turn_saves_and_resolves_its_duplicate_card(setup):
    """A chip AND a card for one fact: the grounded save wins, the card is resolved."""
    jobs, _, store = setup(
        [output([{"kind": "preference", "text": "Thích trà xanh."}])]
    )
    owner = uuid4()
    item = turn(owner, "Nhớ giúp mình là mình thích trà xanh nhé", explicit=True)
    proposal = store.propose(
        owner,
        [{"op": "add", "kind": "preference", "text": "Người dùng thích trà xanh."}],
        origin="explicit",
        reason="propose_mode",
        source={"conversation_id": item.conversation_id, "turn_id": item.turn_id},
    )
    jobs.turn_completed(item)
    saved, rejected, done = await terminal(jobs, owner, item.turn_id)
    assert saved["type"] == "saved" and done["state"] == "saved"
    assert [op["text"] for op in saved["ops"]] == ["Thích trà xanh."]
    assert rejected["type"] == "rejected" and rejected["code"] == "duplicate_saved"
    assert rejected["proposal_id"] == proposal["id"]
    assert rejected["turn_id"] == str(item.turn_id)
    view = store.view(owner)
    assert [entry["text"] for entry in view.entries] == ["Thích trà xanh."]
    assert view.proposals == ()


@pytest.mark.asyncio
async def test_a_card_for_another_fact_of_the_turn_stays(setup):
    jobs, _, store = setup([output([{"kind": "about_user", "text": "Tên là Leiz."}])])
    owner = uuid4()
    item = turn(owner, "Mình tên Leiz, nhớ giúp mình nhé", explicit=True)
    store.propose(
        owner,
        [{"op": "add", "kind": "preference", "text": "Thích trà xanh."}],
        origin="explicit",
        reason="propose_mode",
        source={"conversation_id": item.conversation_id, "turn_id": item.turn_id},
    )
    jobs.turn_completed(item)
    saved, done = await terminal(jobs, owner, item.turn_id)
    assert saved["type"] == "saved" and done["state"] == "saved"
    assert len(store.view(owner).proposals) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "message, card, fact",
    [
        ("Mình tên Leiz, nhớ giúp mình nhé", "Name is Leiz.", "Tên là Leiz."),
        (
            "Mình đang viết CV để xin việc làm, nhớ giúp mình nhé",
            "Người dùng đang viết CV xin việc.",
            "Đang viết CV để xin việc làm.",
        ),
    ],
)
async def test_the_save_closes_the_card_of_a_turn_with_a_file(
    setup, message, card, fact
):
    """memory.remember only asks on such a turn; the same fact is not left as a card too."""
    jobs, _, store = setup([output([{"kind": "about_user", "text": fact}])])
    owner = uuid4()
    item = turn(owner, message, tainted=True, explicit=True, agent_texts=(card,))
    store.propose(
        owner,
        [{"op": "add", "kind": "about_user", "text": card}],
        origin="explicit",
        reason="external_content",
        source={"conversation_id": item.conversation_id, "turn_id": item.turn_id},
    )
    jobs.turn_completed(item)
    saved, rejected, _ = await terminal(jobs, owner, item.turn_id)
    assert (saved["type"], rejected["code"]) == ("saved", "duplicate_saved")
    view = store.view(owner)
    assert [entry["text"] for entry in view.entries] == [fact]
    assert view.proposals == ()


@pytest.mark.asyncio
async def test_a_correction_added_beside_the_old_entry_updates_it(setup):
    """'không còn làm Go nữa, giờ làm Rust' was added; 'backend bằng Go' stayed."""
    jobs, _, store = setup(
        [output([{"kind": "fact", "text": "Làm backend bằng Rust."}])]
    )
    owner = uuid4()
    entry, _ = store.add(owner, "Làm backend bằng Go.", "project", origin="auto")
    item = turn(owner, "Mình không còn làm Go nữa, giờ làm Rust")
    jobs.turn_completed(item)
    saved, done = await terminal(jobs, owner, item.turn_id)
    assert done["state"] == "saved"
    assert [(op["op"], op["entry_id"], op["text"]) for op in saved["ops"]] == [
        ("update", entry["id"], "Làm backend bằng Rust.")
    ]
    assert [row["text"] for row in store.view(owner).entries] == [
        "Làm backend bằng Rust."
    ]


@pytest.mark.asyncio
async def test_a_one_off_reminder_is_never_saved(setup):
    jobs, _, store = setup(
        [output([{"kind": "fact", "text": "Muốn được nhắc uống nước sau 30 phút."}])]
    )
    owner = uuid4()
    item = turn(owner, "Nhắc mình uống nước sau 30 phút")
    jobs.turn_completed(item)
    (done,) = await terminal(jobs, owner, item.turn_id)
    assert (done["state"], done["code"]) == ("none", "one_off_task")
    assert store.view(owner).entries == ()


@pytest.mark.asyncio
async def test_pending_stays_true_while_a_picked_job_waits_or_runs(setup):
    """IndexJobs yield to an extraction in its quiet wait and in its CORE call, not only while queued."""
    blocked = Blocked()
    jobs, service, _ = setup([blocked], quiet_seconds=0.05)
    owner = uuid4()
    assert jobs.pending() is False
    jobs.turn_completed(turn(owner))
    assert jobs.pending() is True
    await asyncio.sleep(0.01)
    # Popped from the queue and in its quiet sleep: still pending.
    assert not any(jobs._jobs.values()) and jobs.pending() is True
    await asyncio.wait_for(blocked.started.wait(), 2)
    assert jobs.pending() is True
    await jobs.close()
    assert blocked.cancelled == 1 and jobs.pending() is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure", [IncompleteCompletion("INCOMPLETE", "{"), RuntimeError("x")]
)
async def test_a_failed_confirm_question_loses_nothing_else(setup, failure):
    """What needed no confirmation was lost with it, and never tried again (review)."""
    jobs, service, store = setup([output(delete=["e1", "e2"]), failure])
    service.inference.part = "to_forget"
    owner = uuid4()
    for text in ("Nuôi một con chó tên Lu.", "Mã dự án là X7."):
        store.add(owner, text, "fact", origin="auto")
    item = turn(owner, "Quên con chó đi, quên luôn mã dự án")
    jobs.turn_completed(item)
    await terminal(jobs, owner, item.turn_id)
    assert [row["text"] for row in store.view(owner).entries] == [
        "Nuôi một con chó tên Lu."
    ]
