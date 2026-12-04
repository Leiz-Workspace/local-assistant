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
        # Audit finding 9: common request phrasings the first detector missed.
        ("Cho tôi file excel tổng hợp chi phí", {"sheet.create_xlsx"}),
        ("Cho mình xin 1 file excel", {"sheet.create_xlsx"}),
        ("Tôi cần một file Word về hợp đồng", {"doc.create_docx"}),
        ("I need an Excel file of these numbers", {"sheet.create_xlsx"}),
        ("Lưu kết quả vào file csv", {"file.create_csv"}),
        ("Save as CSV", {"file.create_csv"}),
        ("Chuyển nội dung này sang Word", {"doc.create_docx"}),
        ("Đổi bảng này thành file Excel", {"sheet.create_xlsx"}),
        ("Convert this table to markdown", {"file.create_md"}),
        ("Can you put this in a spreadsheet?", {"sheet.create_xlsx"}),
        ("Tạo report.md", {"file.create_md"}),
        ("Write the results to report.md", {"file.create_md"}),
        ("tạo data.csv", {"file.create_csv"}),
        ("Tạo hình con mèo", {"image.generate"}),
        ("Tôi muốn một bức tranh về Hà Nội", {"image.generate"}),
        ("I want a beautiful picture of a sunset", {"image.generate"}),
        # Writing a summary into a file is a request; summarizing a file is not (below).
        (
            "Write a project summary with goals and progress into a Word file",
            {"doc.create_docx"},
        ),
        ("Tóm tắt rồi xuất ra file Word", {"doc.create_docx"}),
        # A comma ends a refusal: the request after it still counts.
        ("Không, tạo file Word đi", {"doc.create_docx"}),
        # Round-2 review: a negated kind after a real request verb is declined.
        ("Tạo file Excel, không cần Word", {"sheet.create_xlsx"}),
        ("Tạo file Excel, không cần file Word nhé", {"sheet.create_xlsx"}),
        ("Tạo file Excel chứ không phải Word", {"sheet.create_xlsx"}),
        ("Xuất ra Excel thay vì Word", {"sheet.create_xlsx"}),
        ("Create a CSV, not a Word file", {"file.create_csv"}),
        ("Create a CSV, no Word file", {"file.create_csv"}),
        ("Create a Word file and not an Excel file", {"doc.create_docx"}),
        ("Make an Excel file without a CSV", {"sheet.create_xlsx"}),
        ("Make a spreadsheet, not a markdown file", {"sheet.create_xlsx"}),
        # A kind named before the only request verb is not what that verb creates.
        ("Không cần Word, tạo file Excel", {"sheet.create_xlsx"}),
        # A negation that does not reach the kind leaves the request alone.
        ("Viết báo cáo không quá 2 trang ra file Word", {"doc.create_docx"}),
        ("Tạo file Word không có hình ảnh", {"doc.create_docx"}),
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
        # Audit finding 8: politeness, how-to questions, reading an existing file, negation.
        "Làm ơn tóm tắt file Excel này",
        "Làm sao mở file docx trên điện thoại?",
        "Viết tóm tắt file Word đính kèm",
        "Write a summary of the attached Word document",
        "Write a summary of the Word document",
        "Viết tóm tắt cho file Word",
        "Viết công thức Excel tính tổng cột A",
        "Làm thế nào để export CSV từ MySQL?",
        "How do I export a table to CSV?",
        "Cách tạo file Excel trên máy Mac",
        "Write a caption for this photo",
        "Viết caption cho ảnh này",
        "Làm gì khi ảnh bị mờ",
        "Làm cho ảnh sáng hơn",
        "Làm ảnh này nét hơn",
        "make this picture brighter",
        "Đừng tạo file Word",
        "Don't create a Word file, just answer",
        "Don\u2019t create a Word file, just answer",
        "I can't make a Word file",
        "tôi không muốn vẽ",
        "Tôi không cần file Excel",
        "Đổi tên file Excel",
        "Convert csv to json",
        "Tôi muốn xem ảnh",
        "Tôi cần đọc file Excel này",
        "Cho tôi biết file csv này có bao nhiêu dòng",
        "Lưu ý file Excel có công thức",
        "Write a SQL query to export CSV",
        "Write a Python script that parses CSV",
        "Tạo hình thức trình bày",
    ],
)
def test_other_requests_ask_for_nothing(text):
    assert creation_intent(text) == frozenset()


OFFER_EXCEL = "Đây là bảng chi phí. Bạn có muốn mình xuất ra file Excel không?"


@pytest.mark.parametrize("reply", ["Có, làm đi", "Ừ tạo đi", "Yes please", "ok", "Có"])
def test_agreement_takes_the_kind_the_assistant_offered(reply):
    """Audit finding 9: a confirmation turn gets the tool the previous turn offered."""
    assert creation_intent(reply) == frozenset()
    assert creation_intent(reply, OFFER_EXCEL) == {"sheet.create_xlsx"}


def test_agreement_to_an_image_offer():
    offer = "Would you like me to generate an image of the lake?"
    assert creation_intent("Yes please", offer) == {"image.generate"}


@pytest.mark.parametrize(
    ("reply", "previous"),
    [
        ("Không", OFFER_EXCEL),
        ("Ok cảm ơn", OFFER_EXCEL),
        ("Có, nhưng gửi qua email", OFFER_EXCEL),
        # A report of a finished file is not an offer.
        ("Có, làm đi", "Mình đã tạo file Excel cho bạn."),
        ("Yes please", "I can't create a Word file here."),
        ("Có", "Bạn có muốn mình tóm tắt file Word này không?"),
        ("Có, làm đi", None),
        ("Có, làm đi", ""),
    ],
)
def test_other_replies_do_not_inherit_an_offer(reply, previous):
    assert creation_intent(reply, previous) == frozenset()


def test_an_explicit_request_wins_over_the_offer():
    assert creation_intent("Không, tạo file Word", OFFER_EXCEL) == {"doc.create_docx"}


def test_no_frozen_corpus_prompt_asks_to_create():
    """The ten measured strata never get a creation tool, so their catalog stays as measured."""
    assert [case.case_id for case in corpus() if creation_intent(case.prompt)] == []


def test_no_frozen_corpus_prompt_inherits_an_offer():
    """Even after an assistant offer, no corpus prompt is read as an agreement."""
    assert [
        case.case_id for case in corpus() if creation_intent(case.prompt, OFFER_EXCEL)
    ] == []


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


def test_for_request_forwards_the_previous_assistant_turn():
    """Round 2 (ux): production narrowed with for_request(text) only, so 'Có, làm đi' after an
    offer still offered nothing."""
    flags = CreationFlags(documents=True, image=True)
    assert flags.for_request("Có, làm đi").requested == frozenset()
    narrowed = flags.for_request("Có, làm đi", OFFER_EXCEL)
    assert narrowed.requested == {"sheet.create_xlsx"}
    assert narrowed.allows("sheet.create_xlsx")
    assert not narrowed.allows("doc.create_docx")
    # The owner's opt-in flags still decide: an offer never enables a disabled tool.
    assert (
        not CreationFlags()
        .for_request("Có, làm đi", OFFER_EXCEL)
        .allows("sheet.create_xlsx")
    )
    # A declining reply after the same offer asks for nothing.
    assert flags.for_request("Không", OFFER_EXCEL).requested == frozenset()
