"""A question about a file the assistant made reads that file (ADR-253)."""

import io
import zipfile
from types import SimpleNamespace
from uuid import uuid4

import pytest

from apps.harness import edit_plan_tool, made_file_text
from apps.harness.made_files import ABOUT, Wish

WISH = Wish(ABOUT, uuid4(), "Chi phí.xlsx")


def book():
    from openpyxl import Workbook

    made = Workbook()
    made.active.append(["Loa", 3000000])
    made.active.append(["Tổng", "=B1*2"])
    out = io.BytesIO()
    made.save(out)
    return out.getvalue()


@pytest.fixture
def source(monkeypatch):
    async def resolve(store, owner, chosen):
        assert chosen.kind == "artifacts" and chosen.file_id == WISH.identifier
        return {"name": chosen.name, "suffix": "xlsx", "bytes": book()}

    monkeypatch.setattr(edit_plan_tool, "resolve_source", resolve)


def office(made=b"", fails=False):
    async def convert(stream, suffix, target):
        assert stream.fileno() and suffix == "xlsx" and target == "sheets"
        if fails:
            raise RuntimeError("office_unavailable")
        return made, {}

    return SimpleNamespace(office=SimpleNamespace(convert=convert))


@pytest.mark.asyncio
async def test_formulas_are_read_as_values(source):
    one = office("Loa,3000000\nTổng,6000000".encode())
    text = (await made_file_text.evidence(one, None, "o", WISH)).decode()
    assert text.startswith(made_file_text.HEAD + WISH.name) and "Tổng,6000000" in text
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as held:
        held.writestr("Thu.csv", "a,1")
        held.writestr("Chi.csv", "b,2")
    text = await made_file_text.evidence(office(out.getvalue()), None, "o", WISH)
    assert "Sheet Thu\na,1\n\nSheet Chi\nb,2" in text.decode()


@pytest.mark.asyncio
async def test_the_cells_are_read_when_nothing_can_be_worked_out(source):
    for tools in (office(fails=True), SimpleNamespace(office=None)):
        text = (await made_file_text.evidence(tools, None, "o", WISH)).decode()
        assert "Loa" in text and "3.000.000" in text


@pytest.mark.asyncio
async def test_a_long_file_is_cut_and_a_lost_one_is_no_evidence(source, monkeypatch):
    long = office(("a" * 20000).encode())
    text = (await made_file_text.evidence(long, None, "o", WISH)).decode()
    assert text.endswith(made_file_text.CUT) and len(text) < 9200

    async def gone(*_):
        raise edit_plan_tool.EditPlanError("code_input_missing", 422)

    monkeypatch.setattr(edit_plan_tool, "resolve_source", gone)
    assert await made_file_text.evidence(long, None, "o", WISH) is None


def test_every_place_is_named_once():
    lines = [("Slide 1", "a"), ("Slide 1", "b"), ("Slide 2", "c")]
    assert made_file_text.by_place(lines) == "[Slide 1]\na\nb\n[Slide 2]\nc"
