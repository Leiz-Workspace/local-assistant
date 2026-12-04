"""Host detection of the artifact kinds a user's own message asks to create."""

import pytest

from benchmarks.tool_policy.corpus import corpus
from src.application.services.creation_intent import creation_intent, memory_intent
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


# --- memory intent (ADR-203 §16) ---------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "Hãy nhớ giúp mình là mình thích trà xanh.",
        "hãy nhớ: mình dị ứng tôm",
        "Nhớ giúp mình số phòng là 402",
        "Nhớ hộ mình là thứ Sáu mình nghỉ",
        "Ghi nhớ: mình dị ứng tôm.",
        "Bạn hãy ghi nhớ rằng mình ăn chay",
        "Làm ơn nhớ là mình ở Hà Nội",
        "Vui lòng ghi nhớ địa chỉ giao hàng của mình",
        "Từ giờ ghi nhớ là mình tên Lan",
        "Nhớ rằng mình sinh năm 1990.",
        "Đừng quên là mình dị ứng sữa",
        "Lưu điều này vào trí nhớ: mình thích mèo",
        "Hãy nhớ giúp mình là mình không ăn cay",
        "Tóm tắt bài này. Hãy nhớ giúp mình là mình thích bản ngắn.",
        "Bạn có nhớ tên mình không?\nHãy nhớ giúp mình: mình tên Lan.",
        "HÃY NHỚ GIÚP MÌNH NHÉ",
        # Decomposed (NFD) input is normalized before matching.
        "Ha\u0303y nho\u031b\u0301 giu\u0301p mi\u0300nh la\u0300 mi\u0300nh thi\u0301ch tra\u0300",
        "Please remember that I prefer metric units.",
        "Remember that my daughter is called Mai.",
        "Remember: I'm vegetarian",
        "OK, remember my wife's birthday is May 2.",
        "Don't forget that I work nights.",
        "Save this to your memory: I use Linux.",
    ],
)
def test_memory_intent_detects_explicit_requests_to_remember(text):
    assert memory_intent(text) is True


@pytest.mark.parametrize(
    "text",
    [
        # Questions and recalling.
        "Bạn có nhớ mình tên gì không?",
        "bạn có nhớ mình thích gì",
        "Nhớ không?",
        "Nhớ không",
        "Bạn còn nhớ hôm qua mình nói gì?",
        "Nhớ giúp mình được không",
        "Hãy nhớ giúp mình là mình thích trà?",
        "Bạn nhớ giúp mình xem hôm qua mình nói gì",
        "Hãy nhớ lại cuộc trò chuyện trước",
        "Bạn nhớ ra chưa",
        "Do you remember my name?",
        "Can you remember what I said?",
        "Remember when we met?",
        "Could you remember that I like tea?",
        # Statements and nouns.
        "Mình nhớ là hôm qua trời mưa.",
        "Tôi nhớ rằng bạn đã nói vậy.",
        "Mình nhớ bạn quá",
        "I remember that day.",
        "Biên bản ghi nhớ giữa hai công ty là gì?",
        "Soạn biên bản ghi nhớ hợp tác",
        "Cho mình xin bản ghi nhớ",
        "Ghi nhớ của tôi là gì",
        # Negated or how-to.
        "Không cần nhớ giúp đâu.",
        "Đừng nhớ cái này",
        "Làm sao để bạn ghi nhớ giúp mình?",
        "How do I make you remember that I like tea",
        # Unrelated requests.
        "Tính tổng các khoản trong tệp",
        "Lưu file Excel vào máy",
        "Lưu biến vào bộ nhớ đệm",
        "What is memory?",
        "Store in memory a list of numbers",
        "Remember to keep it short.",
        "",
        "   ",
        None,
        42,
    ],
)
def test_memory_intent_refuses_questions_statements_and_negations(text):
    assert memory_intent(text) is False


@pytest.mark.parametrize(
    "text",
    [
        # A question word at the end asks, even without "?".
        "Bài hát 'Hãy nhớ tên anh' của ai",
        "Hãy nhớ giúp mình tên bài hát đó là gì",
        "Hãy nhớ giúp mình tên bài hát đó là gì vậy",
        "Nhớ giúp mình cái này ở đâu",
        "Nhớ giúp mình giá bao nhiêu",
        "Hãy nhớ giúp mình làm thế nào",
        "Remember my name is what",
        # Quoted, translated or discussed text.
        "Câu 'please remember me' nghĩa là gì",
        "Câu “Hãy nhớ lấy lời tôi” trích từ đâu ra",
        'Tiêu đề "Hãy nhớ giúp mình" có hay không',
        'Đặt tên cho bài viết là "Hãy nhớ giúp mình" đi',
        "Phân tích bài thơ Hãy nhớ lấy lời tôi",
        "Dịch sang tiếng Anh: Hãy nhớ mang ô",
        "Dịch: Don't forget that you are loved",
        "Translate: please remember to smile",
        "Remember me when I'm gone lyrics",
        "Lời bài hát Hãy nhớ giúp anh",
        "Remember me",
        # Reported speech: someone asks the speaker, not the assistant.
        "Ông ấy nhờ tôi nhớ giúp số điện thoại",
        "Anh ấy bảo: hãy nhớ mang ô",
        "Mẹ dặn hãy nhớ mang ô",
        "Cô giáo nói rằng hãy nhớ ôn bài",
        "He told me to remember that",
        "She said: please remember the milk",
        # "nhớ giúp" after a noun describes something that helps memorise.
        "Mẹo nhớ giúp học từ vựng nhanh",
        "Viết code Python: hàm nhớ giúp cache kết quả",
        "Phương pháp ghi nhớ giúp học sinh tiến bộ",
    ],
)
def test_memory_intent_refuses_quoted_reported_and_question_word_shapes(text):
    assert memory_intent(text) is False


@pytest.mark.parametrize(
    "text",
    [
        # Neighbours of the refused shapes that still ask.
        "Hãy nhớ giúp mình là mình tên Mai",
        "Hãy nhớ giúp mình là mình thích ngôi sao",
        'Hãy nhớ giúp mình: "mật khẩu wifi là abc"',
        "Please remember I live in 'Hà Nội'",
        "Bạn ơi, nhớ giúp mình là mai họp lúc 9h",
        "Bạn ơi nhớ giúp mình là mình thích trà",
        "Bạn nhớ giúp mình nhé",
        "Tôi muốn bạn nhớ giúp tôi rằng tôi ăn chay",
        "Anh nhờ em nhớ giúp anh là mai họp",
        "Mình dặn bạn: hãy nhớ mình dị ứng tôm",
        "Ok, nhớ giúp mình là mình dùng Linux",
        "Đọc tệp này xong, nhớ giúp mình số phòng là 402",
        "Don't forget that I'm vegan",
    ],
)
def test_memory_intent_keeps_requests_next_to_refused_shapes(text):
    assert memory_intent(text) is True


def test_no_frozen_tpe2_prompt_carries_memory_intent():
    """The frozen corpus never asks to remember, so its step-0 catalogs stay as measured."""
    from benchmarks.scripts import tpe2_production_o2 as runner

    strata = runner.STRATA + runner.CREATE_STRATA + runner.EXTRA_STRATA
    cases = runner.select_cases(strata)
    assert len(cases) >= len(corpus())
    assert not [
        case.case_id for case in cases if memory_intent(runner.prompt_for(case))
    ]


@pytest.mark.parametrize(
    "text",
    [
        "Tính tổng số tiền các khoản chi trong tệp",
        "Tổng chi tiêu tháng này là bao nhiêu?",
        "Cộng các số trong bảng giúp mình",
        "Trung bình mỗi ngày tiêu bao nhiêu?",
        "Chênh lệch giữa hai năm là bao nhiêu phần trăm?",
        "What is the total of column C?",
        "Calculate the average price on that page",
        "Tạo bảng tính Excel tính lãi tiết kiệm 12 tháng",
        "Hãy tính trung bình cột B",
        "Compute the total",
        "What is the sum of the values?",
        "Tính tổng các thuộc tính số trong tệp",
        # Verification of the final review fix: an excluded noun must not hide a real request.
        "sum up 12, 15 and 30",
        "Sum up the sales figures in the attached CSV",
        "Cộng sản lượng ba tháng trong tệp",
        "Tiền công cộng tiền thưởng tháng này là bao nhiêu?",
        "Đọc tệp rồi tính hiệu quả sử dụng vốn (ROE) cho từng năm",
        "Tính chính xác độ lệch chuẩn của dãy số",
        "Tính khí thải CO2 cho 3 xe trong bảng",
        "Mua 3kg cá tính bao nhiêu tiền nếu 1kg giá 80 nghìn?",
        "What's the total solar output of the panels in kWh?",
        "What is the average user rating?",
        "Compute pricing for 3 instances at 0.2 USD/hour",
        "Dự tính chi phí cho chuyến đi từ các khoản trong tệp",
        "Bản tính toán chi phí",
        # Second verification pass.
        "Sum up the revenue for Q1 and Q2",
        "Sum up all of the numbers in the file",
        "Vậy tính ra là bao nhiêu tiền?",
        "Tính từ 1/1 đến 30/6 là bao nhiêu ngày?",
        "Tính tới tháng 12 thì lãi được bao nhiêu?",
        "Cộng với nhau để biết được bao nhiêu",
        "Bạn có tính hiệu quả đầu tư giúp mình được không?",
        "Mình có tính chính xác được tiền thuế không?",
        # Third verification pass.
        "What's 20% of 85?",
        "Giảm 20% thì giá còn bao nhiêu?",
        "Đọc báo cáo, lợi nhuận tăng bao nhiêu % so với năm trước?",
        "What are the totals per region?",
        "Show percentages per category",
        "Doanh thu bình quân mỗi tháng trong file là bao nhiêu?",
        "Read the CSV and give me the median price",
        "Sum up the report totals",
        "Sum up the costs in it",
        "Read the file.\nThen compute the total.",
    ],
)
def test_compute_intent_detects_a_requested_calculation(text):
    from src.application.services.creation_intent import compute_intent

    assert compute_intent(text) is True


@pytest.mark.parametrize(
    "text",
    [
        "Tổng hợp nội dung bài báo này",
        "Tổng quan về Hà Nội",
        "Máy tính của tôi bị chậm",
        "Làm bảng tính Excel so sánh giá 5 mẫu điện thoại",
        "Tính năng mới của iOS là gì?",
        "Cộng đồng Python Việt Nam",
        "Summarize this page",
        "Giá vàng hôm nay bao nhiêu?",
        # Final review 2026-12-04: compound nouns and names offered calc after every read.
        "Đọc tệp và cho biết các thuộc tính của lớp User",
        "Trong tệp, giới tính của nhân viên được ghi thế nào?",
        "Trang này nói gì về tính bảo mật của hệ thống?",
        "Tìm thông tin về Tổng cục Thống kê",
        "Ai là tổng bí thư hiện nay?",
        "Đọc bài báo về Đảng Cộng sản Việt Nam",
        "Tìm các dịch vụ công cộng ở Hà Nội",
        "Tệp này mô tả máy vi tính đời đầu như thế nào?",
        "Sum up the document in three bullets",
        "Open the article about a total solar eclipse",
        "Read the README for the compute module",
        "Is the average person able to understand this paper?",
        "Đánh giá tính khả thi của dự án trong tệp",
        "Kiểm tra tính hợp lệ của dữ liệu",
        "What does the page say about cloud compute pricing models?",
        "Bài viết nói gì về cá tính của nhân vật?",
        "Xác minh tính chính xác của số liệu trong báo cáo",
        "Phân tích tính khả thi của dự án trong tệp",
        "Kiểm tra tính nhất quán của dữ liệu",
        "Đọc tệp và cho biết tính ứng dụng của nghiên cứu",
        "Tổng thư ký Liên Hợp Quốc là ai?",
        "Dự án này có tính khả thi không?",
        "sum up the key points of the meeting",
        "Can you sum up?",
        "Tính đến nay công ty có những sản phẩm gì?",
        "Tính đến năm 2025, công ty có những sản phẩm nào?",
        "Tóm tắt các sự kiện tính từ năm 1975",
        "Kế hoạch của mình có tính khả thi không?",
        "Ứng dụng của bạn có tính bảo mật không?",
        "Hệ thống có tính bảo mật được đánh giá cao không?",
        "Phân tích tính cấp thiết của đề tài",
        "Tóm tắt tính mới của nghiên cứu",
        "Đọc file và nhận xét tính logic của lập luận",
        "Trang này nói gì về tính toán lượng tử?",
        "Đọc về cuộc tổng tiến công Mậu Thân",
        "Tìm tổng đại lý Honda ở Hà Nội",
        "Read the docs on Google Compute Engine",
        "Summarize the paper about compute-optimal scaling",
        "",
        None,
    ],
)
def test_compute_intent_ignores_words_that_name_things(text):
    from src.application.services.creation_intent import compute_intent

    assert compute_intent(text) is False


def test_no_frozen_tpe2_prompt_but_one_computing_creation_carries_compute_intent():
    """calc after a read stays out of every measured catalog except one computing C case."""
    from benchmarks.scripts import tpe2_production_o2 as runner
    from src.application.services.creation_intent import compute_intent

    strata = ["N", "S", "I", "M", "A", "R", "J", "L", "F", "W", "C", "G", "R2", "T"]
    hits = [
        case.case_id
        for case in runner.select_cases(strata)
        if compute_intent(runner.prompt_for(case))
    ]
    assert hits == ["vi-c-xlsx-003"]


@pytest.mark.parametrize(
    "seed",
    [
        "về tính bảo mật ",
        "dự án có tính khả thi không ",
        "the compute module ",
        "tạo file word ",
        "không tạo file word ",
        "hãy nhớ ",
        "dịch nhớ giúp ",
        "vẽ ảnh ",
        # Final verification: unmatched German quotes and long whitespace after a question word.
        "Er sagte „Hallo“ und ging weiter. ",
        "“",
        "không" + " " * 2000 + "x",
    ],
)
def test_intent_detectors_stay_linear_on_a_maximal_message(seed):
    """Verification round 3: a 262144-character message took 52 s (compute_intent) and about
    160 s (creation_intent) inside the async chat handler; each detector must stay linear."""
    import time

    from src.application.services.creation_intent import (
        compute_intent,
        creation_intent,
        memory_fact,
        memory_intent,
    )

    text = (seed * 300000)[:262144]
    for detector in (compute_intent, creation_intent, memory_intent, memory_fact):
        started = time.monotonic()
        detector(text)
        assert time.monotonic() - started < 10, detector.__name__
