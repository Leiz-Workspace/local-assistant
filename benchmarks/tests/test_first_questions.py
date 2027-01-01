"""The measurement of the closed questions before the first word: its rows and its bars."""

import json

import pytest

from benchmarks.first_questions import run
from benchmarks.memory_facts.run import RECALL_FOUND


class Core:
    """CORE that wants an earlier conversation for a word and a look-up for another."""

    def __init__(self, blind=False):
        self.blind, self.asked = blind, []

    async def plan(self, messages, *, schema, **_):
        fields = schema.get("properties")
        if fields is None:
            return '"xong"', {}
        self.asked.append(set(fields))
        text = messages[-1]["content"].rsplit("\n", 1)[1]
        answer = {name: "" for name in fields}
        if "kind" in fields:
            law = "phạt" in text
            answer |= {"kind": "law" if law else "other", "about": "vượt đèn đỏ"}
        if "needs" in fields:
            answer |= {"needs": "hôm trước" in text, "time_named": "no_time"}
            if self.blind and "kind" in fields:
                answer["needs"] = False
        return json.dumps(answer), {}


ROWS = [
    {"id": "x1", "text": "hôm trước chốt giá nào", "needs": True, "looks_up": "no"},
    {"id": "x2", "text": "vượt đèn đỏ phạt sao", "needs": False, "looks_up": "law"},
    {"id": "x3", "text": "tại sao trời xanh", "needs": False, "looks_up": "no"},
]


@pytest.mark.asyncio
async def test_each_message_is_asked_both_ways_and_a_loss_fails(capsys):
    core = Core()
    assert await run.measure(core, ROWS) is True
    told = capsys.readouterr().out
    assert told.count("{'found': 1, 'wrong': 0, 'kinds': 2}") == 2 and "BAD" not in told
    # Two questions apart, one joined, for every message.
    assert len(core.asked) == 9
    assert sum({"kind", "needs"} <= fields for fields in core.asked) == 3
    assert await run.measure(Core(blind=True), ROWS) is False


def test_the_recall_bar_holds_even_when_both_ways_miss_it():
    rows = [dict(ROWS[0], id=f"r{n:02d}") for n in range(20)]
    few = [(n < RECALL_FOUND - 1, "", "no", "") for n in range(20)]
    assert run.as_good(rows, few, few) is False
    enough = [(n < RECALL_FOUND, "", "no", "") for n in range(20)]
    assert run.as_good(rows, enough, enough) is True


def test_every_message_has_both_answers_and_is_in_one_set_only():
    unseen = json.loads(run.MESSAGES.read_text(encoding="utf-8"))["unseen"]
    rows = [*run.known_rows(), *unseen]
    assert len(rows) == 60 + 68 + 40
    assert len({row["id"] for row in rows}) == len(rows)
    assert len({(row["text"], row.get("earlier")) for row in rows}) == len(rows)
    for row in rows:
        assert row["looks_up"] in (*run.request_intent.LOOKED_UP, "no")
        assert not (row["needs"] and row["looks_up"] != "no")
