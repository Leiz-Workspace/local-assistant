"""Host detection of the artifact kinds a user's own message asks to create."""

import pytest

from benchmarks.tool_policy.corpus import corpus
from src.application.services.creation_intent import creation_intent
from src.application.services.tool_registry import CREATE_TOOLS, CreationFlags


@pytest.mark.parametrize(
    "text, expected",
    [
        ("Tạo file Word có hình ảnh minh họa", {"doc.create_docx"}),
        ("Create a Word document with an image of the team", {"doc.create_docx"}),
        ("Lập bảng tính chi phí đám cưới", {"sheet.create_xlsx"}),
        ("Make a simple CSV of 3 cities", {"file.create_csv"}),
        ("Xuất ra file markdown ghi chú buổi họp", {"file.create_md"}),
        ("Tạo cho tôi một bức ảnh hoàng hôn trên biển", {"image.generate"}),
        ("Vẽ một chú mèo đội nón lá", {"image.generate"}),
        ("Generate a cute cartoon picture of a dragon", {"image.generate"}),
        (
            "Tạo file Word và một file Excel cho dự án",
            {"doc.create_docx", "sheet.create_xlsx"},
        ),
        ("Tìm giá vàng rồi tạo file Excel tổng hợp", {"sheet.create_xlsx"}),
    ],
)
def test_requested_kinds_are_detected(text, expected):
    assert creation_intent(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "Hãy chào ngắn gọn.",
        "vẽ biểu đồ doanh thu theo quý",
        "draw a flowchart of the login process",
        "Ảnh hưởng của mưa tới giao thông là gì?",
        "Ghi đè file nguồn",
        "Sửa file Word đính kèm cho đúng chính tả",
        "Tìm ảnh hồ Ba Bể trên web",
        "Viết một đoạn văn về mùa thu",
        "File Word này nói gì?",
        "",
        None,
    ],
)
def test_other_requests_ask_for_nothing(text):
    assert creation_intent(text) == frozenset()


def test_no_frozen_corpus_prompt_asks_to_create():
    """The ten measured strata never get a creation tool, so their catalog stays as measured."""
    assert [case.case_id for case in corpus() if creation_intent(case.prompt)] == []


def test_flags_narrow_to_the_requested_kinds():
    flags = CreationFlags(documents=True, image=True)
    assert all(flags.allows(name) for name in CREATE_TOOLS)
    narrowed = flags.for_request("Tạo file Excel theo dõi chi tiêu")
    assert [name for name in CREATE_TOOLS if narrowed.allows(name)] == [
        "sheet.create_xlsx"
    ]
    assert not any(flags.for_request("Xin chào").allows(name) for name in CREATE_TOOLS)
    # The owner's flags still win: no image without the image flag.
    assert (
        not CreationFlags(documents=True)
        .for_request("Vẽ một con mèo")
        .allows("image.generate")
    )
