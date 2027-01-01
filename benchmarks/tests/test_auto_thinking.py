"""The sums and the stop file of the Auto thinking measurement; no model."""

import json

import pytest

from benchmarks.auto_thinking import run


def answers(rows):
    """Stored answers of one repeat: {case: (fast right, balanced right)}."""
    stored = {}
    for case, (fast, balanced) in rows.items():
        stored["fast", 1, case] = (fast, 9.0)
        stored["answer-balanced", 1, case] = (balanced, 25.0)
    return stored


def test_auto_takes_the_balanced_answer_only_where_the_question_said_yes():
    rows = {
        "a": (False, True),
        "b": (True, True),
        "c": (True, False),
        "d": (False, True),
    }
    chosen = {"a": True, "b": False, "c": False, "d": True}
    result = run.auto_result(chosen, answers(rows))
    assert (result["fast"], result["balanced"], result["auto"]) == (2, 3, 4)
    assert (result["share"], result["added_seconds"]) == (0.5, 8.0)
    assert run.auto_passes(result)
    # A choice no better than chance is no reason to make some messages wait.
    assert not run.auto_passes({**result, "auto": 2, "even": 2.5})


@pytest.mark.asyncio
async def test_the_stop_file_ends_the_run_before_the_next_request(
    tmp_path, monkeypatch, capsys
):
    stop, asked = tmp_path / "STOP", []

    async def ask(*args):
        asked.append(args[-1])
        stop.touch()
        return {"answer": "direct"}

    monkeypatch.setattr(run, "ask", ask)
    assert await run.main(["--stop-file", str(stop)]) == 3
    assert len(asked) == 1 and "STOPPED" in capsys.readouterr().out


def test_the_own_questions_are_half_simple_and_half_hard():
    rows = json.loads(run.QUESTIONS.read_text(encoding="utf-8"))
    assert len({row["text"] for row in rows}) == len(rows) == 40
    assert sum(row["think"] for row in rows) == 20
