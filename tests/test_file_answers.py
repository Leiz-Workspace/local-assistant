"""What the chat says about a file made from a template comes from the file (ADR-240)."""

from types import SimpleNamespace

import pytest

from apps.harness import document_tools
from apps.harness.routes import answer_from_files
from src.application.services import file_answers

ROW = dict(id="a", name="Lịch vay.xlsx", media_type="x", size=9, sha256="0" * 64)


@pytest.mark.parametrize(
    "kind,value,text",
    [
        ("money", 800000000, "800.000.000 đồng"),
        ("rate", 0.085, "8,5%"),
        ("date", 46388, "01/01/2027"),
        ("number", 1234.5, "1.234,5"),
        ("text", "Lan", "Lan"),
    ],
)
def test_a_cell_is_told_as_a_person_reads_it(kind, value, text):
    assert file_answers.shown_value({"kind": kind}, value) == text


def test_a_long_list_says_how_many_more():
    assert file_answers.listed(["a", "b", "c"], 2) == "a; b và 1 mục khác"


def test_the_host_answer_travels_with_the_file():
    plan = dict(
        title="Lịch vay",
        work=dict(id="x", name="X", basis=[]),
        page="",
        review=[],
        told=dict(template="Lịch trả góp", text="- Đã ghi."),
    )
    _, result, _ = document_tools.creation_text("docx", ROW, plan)
    assert result["answer"].startswith("Đã tạo tệp **Lịch vay.xlsx** theo mẫu")
    _, result, _ = document_tools.creation_text("docx", ROW, {**plan, "told": None})
    assert "answer" not in result


@pytest.mark.parametrize(
    "told,states,expected",
    [
        (["A"], ["completed"], "A"),
        (["A", "B"], ["completed", "completed"], "A\n\nB"),
        (["A"], ["failed", "completed"], "A"),
        # The model speaks after a search, and of a file it planned itself.
        (["A"], ["completed", "completed"], None),
        (["A", None], ["completed", "completed"], None),
        ([], ["completed"], None),
    ],
)
def test_only_a_turn_of_templated_files_is_answered_by_the_host(told, states, expected):
    seen = [SimpleNamespace(state=state) for state in states]
    result = SimpleNamespace(observations=seen)
    registry = SimpleNamespace(file_answers=told)
    assert answer_from_files(result, registry) == expected
