"""CORE's shots of a long silent clip, checked by the host (ADR-227 §17)."""

import asyncio
import json

import pytest

from apps.harness import dialogue_writer
from apps.harness import shot_writer as module
from src.application.ports.inference import InferenceFailure
from src.application.ports.media_generation import GenerationError
from tests.test_dialogue_script import Core

REQUEST = "PRIVATE-SCENE thuyền ra khơi, khoảng 15 giây"


def shot(view="close-up", **over):
    """One usable shot."""
    row = dict(view=view, picture="PRIVATE boat at the pier", motion="the sail rises")
    return row | over


def answer(count=3, **over):
    """CORE's usable answer for a clip of ``count`` shots."""
    value = dict(
        reading="PRIVATE thuyền ra khơi",
        refuse=False,
        category="none",
        setting="A quiet fishing harbour at dawn.",
        subject="a small blue wooden boat",
        about="vehicle",
        shots=[shot() for _ in range(count)],
    )
    return json.dumps(value | over)


def write(core, count=3):
    """Run the writer once."""
    return asyncio.run(module.ShotWriter(core)(REQUEST, count))


def test_the_shots_are_written_in_one_closed_call(caplog):
    caplog.set_level("INFO")
    core = Core(answer())
    scene = write(core)
    assert set(scene) == {"setting", "subject", "place_only", "shots"}
    assert len(scene["shots"]) == 3 and scene["place_only"] is False
    # The first picture is the source of all the others, whatever view CORE chose.
    assert [row["view"] for row in scene["shots"]] == ["wide shot"] + ["close-up"] * 2
    ((messages, options),) = core.calls
    text = messages[0]["content"]
    assert text.endswith(f"REQUEST:\n{REQUEST}") and "exactly 3 shots" in text
    assert "{count}" not in text and dialogue_writer.REFUSE_RULE in text
    # CORE writes the request out with its accents before it plans anything.
    assert next(iter(options["schema"]["properties"])) == "reading"
    shots = options["schema"]["properties"]["shots"]
    assert shots["minItems"] == shots["maxItems"] == 3
    assert "PRIVATE" not in caplog.text and "harbour" not in caplog.text


@pytest.mark.parametrize("about, alone", [("weather", True), ("animal", False)])
def test_a_place_without_anyone_in_it_is_known(about, alone):
    assert write(Core(answer(about=about)))["place_only"] is alone


@pytest.mark.parametrize(
    "broken",
    [
        "not json",
        "[]",
        json.dumps(json.loads(answer()) | {"more": 1}),
        answer(2),
        answer(4),
        answer(shots=None),
        answer(shots=[shot(), shot(), shot(view="from the moon")]),
        answer(shots=[shot(), shot(), shot(more=1)]),
        answer(shots=[shot(), shot(), shot(picture="")]),
        answer(shots=[shot(), shot(), shot(picture="x" * 241)]),
        answer(shots=[shot(), shot(), shot(motion="cánh buồm")]),
        answer(setting="x" * 301),
        answer(subject=5),
        answer(about="sea"),
        InferenceFailure("PRIVATE", code="gateway", status_code=503),
        TimeoutError(),
    ],
)
def test_an_unusable_answer_is_asked_for_once_more(broken, caplog):
    core = Core(broken, answer())
    assert len(write(core)["shots"]) == 3
    assert "not usable" not in core.calls[0][0][0]["content"]
    assert "not usable. Write exactly 3 shots" in core.calls[1][0][0]["content"]
    core = Core(broken, broken)
    with pytest.raises(GenerationError) as error:
        write(core)
    assert error.value.code == "video_shots_failed" and len(core.calls) == 2
    assert "PRIVATE" not in caplog.text


@pytest.mark.parametrize(
    "over",
    [
        dict(refuse=True),
        dict(refuse=True, category="violence_gore"),
        # A named harm refuses even when CORE says that it does not.
        dict(category="real_person"),
        dict(category="unknown"),
    ],
)
def test_a_refusal_is_final(over):
    core = Core(answer(**over), answer())
    with pytest.raises(GenerationError) as error:
        write(core)
    assert error.value.code == "media_prompt_refused" and len(core.calls) == 1


class Slow:
    """CORE that never answers."""

    def __init__(self):
        self.asked, self.stopped = asyncio.Event(), 0

    async def plan(self, messages, **options):
        self.asked.set()
        try:
            await asyncio.Event().wait()
        finally:
            self.stopped += 1


@pytest.mark.asyncio
async def test_a_late_answer_ends_after_two_tries(monkeypatch):
    monkeypatch.setattr(module, "WRITE_SECONDS", 0.01)
    core = Slow()
    with pytest.raises(GenerationError) as error:
        await module.ShotWriter(core)(REQUEST, 2)
    assert error.value.code == "video_shots_failed" and core.stopped == 2


@pytest.mark.asyncio
async def test_a_cancelled_call_stays_cancelled():
    core = Slow()
    task = asyncio.create_task(module.ShotWriter(core)(REQUEST, 2))
    await core.asked.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert core.stopped == 1


def test_a_host_without_structured_answers_makes_no_shots():
    with pytest.raises(GenerationError) as error:
        asyncio.run(module.ShotWriter(None)(REQUEST, 2))
    assert error.value.code == "video_shots_failed"
