"""The measurement of the notes on long files, without CORE."""

import json

import pytest

from benchmarks import whole_notes_kept as run
from src.application.services.whole_notes import OVERVIEW, Reading, Unit, parts_of


class Core:
    """CORE with room for the notes on a few pages only."""

    def ask(self, messages, most, schema=None):
        """One point on the first page of a short part; a long one is cut."""
        text = messages[0]["content"].split("PART:\n")[1]
        if text.count("--- [") > 2:
            return '{"gist": "', False
        at = int(text.partition("--- [")[2].partition("]")[0])
        point = {"at": at, "text": f"Đạt {at}7 điểm", "quote": f"Đạt {at}7 điểm"}
        return json.dumps({"gist": "", "points": [point]}), True


def test_a_part_without_room_is_read_in_halves():
    units = [Unit(n, f"trang {n}", f"Đạt {n}7 điểm.") for n in range(1, 5)]
    reading = Reading(OVERVIEW)
    notes, dropped, failed = run.read(
        Core(), "a.pdf", parts_of(units, reading), reading
    )
    assert [note["at"] for part in notes for note in part["notes"]] == [1, 3]
    assert (dropped, failed) == (0, 0)


def test_a_fact_is_not_found_inside_another_number():
    assert run.told("Tăng 112% và 4 lượt", ["12%", "4 lượt|bốn lượt"]) == (
        "1/2 missing=['12%']"
    )


def test_core_is_not_asked_while_somebody_measures(tmp_path):
    lock = tmp_path / "LOCK"
    lock.touch()
    with pytest.raises(SystemExit):
        run.Core("http://127.0.0.1:1", lock).ask([], 1)
