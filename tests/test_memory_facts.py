"""The measurement of automatic memory: the app's own steps and its scoring (ADR-255)."""

import json

import pytest

from benchmarks.memory_facts import run
from src.application.services.memory_extractor import MAX_PARTS

ROWS = json.loads(run.MESSAGES.read_text(encoding="utf-8"))


class Core:
    """CORE with one kind for every part and one extractor answer."""

    def __init__(self, kind, **lists):
        self.kind = kind
        self.lists = {"add": [], "update": [], "delete": []} | lists

    async def plan(self, messages, *, schema, **_):
        if "1" in schema["properties"]:
            return json.dumps(dict.fromkeys(schema["properties"], self.kind)), {}
        return json.dumps(self.lists), {}


@pytest.mark.asyncio
async def test_a_change_is_scored_by_what_the_memory_holds_afterwards(capsys):
    rows = [row for row in ROWS["changes"] if row["id"] == "c01"]
    update = [{"id": "e1", "kind": "about_user", "text": "Sống ở Đà Nẵng."}]
    line, _ = await run.measure_changes(Core("to_forget", update=update), rows)
    assert line == "right 1/1"
    line, _ = await run.measure_changes(Core("request"), rows)
    assert line == "right 0/1" and "BAD" in capsys.readouterr().out
    entries = [run.entry(0, "A."), run.entry(1, "B.")]
    ops = [{"op": "delete", "entry_id": "m0"}, {"op": "add", "text": "C."}]
    assert run.after(entries, ops) == ["B.", "C."]


@pytest.mark.asyncio
async def test_wishes_are_scored_by_whether_they_last():
    rows = ROWS["wishes"]
    lasting = sum(row["fact"] is not None for row in rows)
    assert lasting >= run.WISHES_SAVED and len(rows) - lasting > run.WISHES_WRONG
    line, passed = await run.measure_wishes(Core("request"), rows)
    assert line == f"saved 0/{lasting} wrong 0/{len(rows) - lasting}" and not passed
    texts = {row["text"] for row in rows}
    assert not texts & {row["text"] for row in ROWS["wishes_tuned"]}


@pytest.mark.asyncio
async def test_notes_are_scored_by_what_they_hold_and_by_their_reason(capsys):
    row = {
        "id": "x",
        "line": "Ăn chay.",
        "text": "Mình ăn chay từ 2020",
        "has": ["2020"],
    }
    assert run.note_result(row | {"why": None}, "Từ 2020.")
    assert not run.note_result(row | {"why": None}, "Từ 2020.\n\n**Vì sao:** vì khỏe.")
    assert run.note_result(row | {"why": "khoe"}, "Từ 2020.\n\n**Vì sao:** vì khỏe.")
    assert not run.note_result(row | {"why": None}, "")
    empty = Core("", details="", why="")
    line, passed = await run.measure_notes(empty, [row | {"why": None}])
    assert line == "right 0/1" and not passed and "BAD" in capsys.readouterr().out
    assert len(ROWS["notes"]) >= run.NOTES_RIGHT
    texts = {row["text"] for row in ROWS["notes"]}
    assert not texts & {row["text"] for row in ROWS["notes_tuned"]}


@pytest.mark.asyncio
async def test_many_facts_are_scored_by_what_is_kept_of_them(capsys):
    about = [
        {"line": "ielts", "has": ["14/3"], "lacks": ["dom"]},
        {"line": "cho", "has": ["dom"]},
    ]
    row = {"about": about, "most": 2}
    whole = [("Ôn IELTS.", "Thi 14/3."), ("Nuôi chó.", "Tên Đốm.")]
    assert run.many_result(row, whole) == (4, 4, True)
    assert run.many_result(row, whole[:1]) == (2, 4, False)
    assert run.many_result(row, [("Ôn IELTS, nuôi chó Đốm.", "14/3")])[2] is False
    assert run.many_result(row, [*whole, ("Thi 14/3.", "")])[2] is False
    assert run.many_result(row, []) == (0, 4, False)
    reason = {"about": [{"line": "", "has": [], "badwhy": "tranh"}], "most": 1}
    assert not run.many_result(reason, [("Dị ứng tôm.", "**Vì sao:** Tránh tôm.")])[2]
    line, passed = await run.measure_many(Core("request"), ROWS["many"][:1])
    assert line == "right 0/1 details 0/7 wrong language 0" and not passed
    assert "BAD" in capsys.readouterr().out
    texts = {row["text"] for row in ROWS["many"]}
    assert len(texts) >= run.MANY_RIGHT
    assert not texts & {row["text"] for row in ROWS["many_tuned"]}


def test_the_use_of_a_line_is_scored_by_whom_it_names_and_what_it_leaves_out():
    row = {"who": "mẹ", "bad": "30 phút"}
    assert run.use_result(
        row, "66 tuổi.\n\n**Cách áp dụng:** Khi nấu cho mẹ, nêm nhạt."
    )
    for note in (
        "**Cách áp dụng:** Khi gợi ý món ăn, nêm nhạt.",
        "**Cách áp dụng:** Khi nấu cho mẹ, chọn món dưới 30 phút.",
        "Nấu cho mẹ.",
        "",
    ):
        assert not run.use_result(row, note), note
    assert run.use_result({"bad": "film"}, "**How to apply:** When cooking, no nuts.")


class Needs:
    """CORE that needs the same notes for every message, and answers with one text."""

    def __init__(self, numbers, text=""):
        self.numbers, self.text, self.memory = numbers, text, []
        self.inference = self

    async def plan(self, messages, **_):
        return json.dumps({"asks": "", "whom": "", "in": self.numbers}), {}

    async def stream(self, messages, *, memory, **_):
        self.memory.append(memory)
        if not self.text:
            raise RuntimeError("no answer")
        delta = {"choices": [{"delta": {"content": self.text}}]}
        yield f"data: {json.dumps(delta)}\n\n".encode()


@pytest.mark.asyncio
async def test_needed_memories_are_scored_by_their_place_in_the_file():
    row = {"id": "x", "memory": "home", "text": "Xe đời nào", "need": [5], "may": []}
    saved = ROWS["memories"]["home"]
    memory = run.render_memory(run.memory_view(saved)).text
    texts = list(run.asked_entries(memory).values())
    car = next(n for n, text in enumerate(texts, 1) if "Vision" in text)
    assert (await run.measure_needs(Needs([car]), [row]))[0] == "missed 0 extra 0 of 1"
    everything = Needs([*range(1, len(texts) + 1)])
    assert (await run.measure_needs(everything, [row]))[0] == "missed 0 extra 1 of 1"
    assert (await run.measure_needs(Needs([0]), [row]))[0] == "missed 1 extra 0 of 1"


@pytest.mark.asyncio
async def test_an_answer_is_scored_by_what_it_brings_up():
    row = {"id": "x", "memory": "home", "text": "Ăn gì", "lacks": r"\bbin\b"}
    good = Needs([0], "Phở bò.")
    assert (await run.measure_answers(good, [row]))[0] == "right 1/1"
    # Only the wish for every answer is left of the memories.
    assert good.memory[0].startswith("- (preference)") and "Bin" not in good.memory[0]
    for core, more in (
        (Needs([0], "Phở, và sữa cho Bin."), {}),
        (Needs([0], "Phở bò."), {"has": "đường"}),
        # A request that failed brought nothing up either.
        (Needs([0]), {}),
    ):
        assert (await run.measure_answers(core, [row | more]))[0] == "right 0/1"


def test_the_messages_beside_saved_memories_are_whole():
    memories = ROWS["memories"]
    for name in ("needs", "answers", "uses"):
        rows, tuned = ROWS[name], ROWS[f"{name}_tuned"]
        assert len({row["id"] for row in rows + tuned}) == len(rows + tuned)
        assert not {row["text"] for row in rows} & {row["text"] for row in tuned}
        for row in rows + tuned:
            if name != "uses":
                assert row["memory"] in memories
            for place in row.get("need", []) + row.get("may", []):
                assert place < len(memories[row["memory"]])


def test_the_messages_of_changes_are_whole():
    rows = ROWS["changes"]
    assert len({row["id"] for row in rows}) == len(rows) >= run.CHANGES_RIGHT
    for row in rows:
        assert row["has"] or row["lacks"]
        # What the memory holds now is never the right end already, unless nothing changes.
        assert row["id"] == "c11" or not run.change_result(row, row["saved"])
    long = [
        row
        for row in rows
        if len(run.extractor.message_parts(row["text"])) == MAX_PARTS
    ]
    assert len(long) == 1
