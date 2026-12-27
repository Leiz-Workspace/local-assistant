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
    flags = CreationFlags(documents=True, image=True, music=True)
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


# ADR-207 Amendment 2026-12-17: a standing instruction opened by a bare "nhớ" (the owner's
# turn-5 sentence was not recognised). Only the verifier's tightened shape counts.
OWNER_STANDING = (
    "Nhớ phải tự phân tích để chọn dùng skill gì chứ không để tôi tự gọi skill"
)


@pytest.mark.parametrize(
    "text",
    [
        OWNER_STANDING,
        "Nhớ là phải tự chọn skill",
        "Từ giờ nhớ phải tự chọn skill",
        "Lần sau nhớ tự chọn skill nhé",
        "Lần sau nhớ phải tự chọn skill",
        "Lần tới, nhớ đừng dùng tiếng Anh",
        "Mai mốt nhớ luôn trả lời ngắn",
        "Nhớ luôn trả lời bằng tiếng Việt",
        "Nhớ luôn luôn trả lời ngắn",
        "Nhớ đừng dùng tiếng Anh",
        "Nhớ tự chọn công cụ nhé",
        "NHỚ PHẢI TỰ CHỌN SKILL",
    ],
)
def test_memory_intent_detects_a_standing_instruction(text):
    assert memory_intent(text) is True


@pytest.mark.parametrize(
    "text",
    [
        "Nhớ luôn rồi",
        "Nhớ luôn",
        "Nhớ tự nhiên quá",
        "Nhớ tự dưng",
        "Nhớ tự hồi đó tới giờ",
        "Nhớ tự lúc nào",
        "Nhớ luôn cả tên nó luôn",
        "Nhớ phải không",
        "Nhớ phải không?",
        "Nhớ phải làm gì",
        "Mình nhớ phải nộp bài hôm nay",
        "Nhớ nhà quá",
        "Nhớ là hôm qua trời mưa",
        "Anh ấy bảo: nhớ phải mang ô",
        "Dịch sang tiếng Anh: Nhớ phải mang ô",
        "Lần sau nhớ không?",
        "Nhớ phải",
        "Nhớ tự",
        "Nhớ phải gọi mẹ lúc 8 giờ tối nay",
        "Nhớ đừng quên họp ngày mai",
        # Unaccented Vietnamese and "Remember to ..." stay out (ambiguous, pinned False).
        "Nho phai tu chon skill",
        "Hay nho tu chon skill",
        "Remember to keep it short.",
    ],
)
def test_memory_intent_refuses_lookalikes_of_a_standing_instruction(text):
    assert memory_intent(text) is False


@pytest.mark.parametrize(
    "text, fact",
    [
        (
            OWNER_STANDING,
            "Phải tự phân tích để chọn dùng skill gì chứ không để tôi tự gọi skill.",
        ),
        ("Nhớ là phải tự chọn skill", "Phải tự chọn skill."),
        ("Từ giờ nhớ phải tự chọn skill", "Phải tự chọn skill."),
        ("Lần sau nhớ tự chọn skill nhé", "Tự chọn skill."),
        ("Lần sau nhớ phải tự chọn skill.", "Phải tự chọn skill."),
        ("Nhớ luôn trả lời bằng tiếng Việt", "Luôn trả lời bằng tiếng Việt."),
        ("Nhớ luôn luôn trả lời ngắn nha!", "Luôn luôn trả lời ngắn!"),
        ("Nhớ đừng dùng tiếng Anh", "Đừng dùng tiếng Anh."),
        ("Nhớ tự chọn công cụ nhé", "Tự chọn công cụ."),
        # Timed one-offs are not facts to keep (the required time-cue guard).
        ("Nhớ phải gọi mẹ lúc 8 giờ tối nay", None),
        ("Nhớ phải nộp báo cáo ngày mai", None),
        ("Lần sau nhớ phải đến lúc 9h", None),
        ("Nhớ phải gọi mẹ lúc 8 giờ hay 9 giờ", None),
        ("Nhớ luôn dậy lúc 6h mỗi ngày", "Luôn dậy lúc 6h mỗi ngày."),
        ("Nhớ tự nhiên quá", None),
    ],
)
def test_memory_fact_of_a_standing_instruction(text, fact):
    from src.application.services.creation_intent import memory_fact

    assert memory_fact(text) == fact


@pytest.mark.parametrize(
    "text, expected",
    [
        ("Nhớ phải gọi mẹ lúc 8 giờ tối nay", True),
        ("gọi lúc 9h", True),
        ("họp lúc 8:30", True),
        ("call me at 7pm tonight", True),
        ("mình thường dậy lúc 6h", False),
        ("Nhớ luôn dậy lúc 6h mỗi ngày", False),
        ("Nhớ phải gọi mẹ lúc 8 giờ hay 9 giờ", True),
        ("Lần sau nhớ tự chọn skill", False),
        ("Từ giờ trả lời ngắn", False),
        ("", False),
        (None, False),
    ],
)
def test_memory_timed_reads_times_from_now(text, expected):
    from src.application.services.creation_intent import memory_timed

    assert memory_timed(text) is expected


# Review 2026-12-17: particles, question tags, "luôn" = "also", a thing pointed at, and
# timed one-offs the first time guard missed. All are False with fact None on 3e9eb20.
@pytest.mark.parametrize(
    "text",
    [
        "Nhớ luôn nhé",
        "Nhớ luôn cái đó",
        "Nhớ luôn vụ đó",
        "Nhớ luôn chuyện này nha",
        "Nhớ luôn tên tôi là An",
        "Nhớ luôn đi",
        "Nhớ luôn này",
        "Nhớ luôn đi chứ",
        "Nhớ đừng quên",
        "Nhớ đừng quên nhé",
        "Nhớ phải hông",
        "Nhớ phải hông, trả lời ngắn",
        "Nhớ phải nhé",
        "Nhớ phải rồi",
        "Nhớ phải rồi mới làm",
        "Nhớ phải à",
        "Nhớ phải ha",
        "Nhớ phải chăng",
        "Nhớ phải đi",
        "Nhớ phải tự chọn skill rồi sửa file đó cho tôi",
        "Nhớ phải sửa file này",
        "Nhớ phải nộp bài trước ngày 20/12",
        "Nhớ phải trả tiền điện trước 25/12",
        "Nhớ phải đi khám thứ 6",
        "Nhớ phải gọi lại cho khách vào thứ Hai",
        "Nhớ phải gọi mẹ lúc tám giờ tối",
        "Nhớ phải gọi mẹ sau 30 phút nữa",
        "Nhớ phải gọi mẹ sau 30 phút",
        "Nhớ phải gọi mẹ hai tiếng nữa",
        "Nhớ phải đóng tiền mùng 5",
        "Nhớ đừng đến muộn vào chủ nhật",
    ],
)
def test_a_standing_opening_without_an_instruction_to_keep_is_refused(text):
    from src.application.services.creation_intent import memory_fact

    assert memory_intent(text) is False
    assert memory_fact(text) is None


@pytest.mark.parametrize(
    "text, fact",
    [
        # A habit word keeps a recurring time: these are facts to keep.
        ("Nhớ phải đi bơi mỗi thứ 7", "Phải đi bơi mỗi thứ 7."),
        (
            "Nhớ phải đóng tiền nhà ngày 5 hàng tháng",
            "Phải đóng tiền nhà ngày 5 hàng tháng.",
        ),
        ("Nhớ phải uống thuốc ngày 2 lần", "Phải uống thuốc ngày 2 lần."),
        # "đi" starts an instruction; only a trailing particle is dropped.
        ("Nhớ phải đi ngủ sớm", "Phải đi ngủ sớm."),
        ("Nhớ phải trả lời ngắn nhé", "Phải trả lời ngắn."),
        ("Nhớ đừng quên trích nguồn", "Đừng quên trích nguồn."),
    ],
)
def test_a_standing_instruction_with_content_still_counts(text, fact):
    from src.application.services.creation_intent import memory_fact

    assert memory_intent(text) is True
    assert memory_fact(text) == fact


@pytest.mark.parametrize(
    "text, expected",
    [
        ("trước ngày 20/12", True),
        ("trước 25/12/2026", True),
        ("đi khám thứ 6", True),
        ("vào thứ Hai", True),
        ("lúc tám giờ tối", True),
        ("lúc mười hai giờ", True),
        ("sau 30 phút nữa", True),
        ("hai tiếng nữa", True),
        ("trong 10 phút", True),
        ("call me in 30 minutes", True),
        ("on Friday", True),
        ("mỗi thứ 7", False),
        ("ngày 5 hàng tháng", False),
        ("ngày 2 lần", False),
        ("mỗi ngày 2 lần", False),
        ("thứ tự ưu tiên", False),
    ],
)
def test_memory_timed_reads_dates_weekdays_and_spans(text, expected):
    from src.application.services.creation_intent import memory_timed

    assert memory_timed(text) is expected


def test_the_frozen_tpe2_corpus_has_no_standing_instruction():
    """The new shape alone matches 0 of the frozen prompts (0/700 at 2026-12-17)."""
    from benchmarks.scripts import tpe2_production_o2 as runner
    from src.application.services.creation_intent import _MEMORY_STANDING

    strata = runner.STRATA + runner.CREATE_STRATA + runner.EXTRA_STRATA
    prompts = [runner.prompt_for(case) for case in runner.select_cases(strata)]
    assert len(prompts) >= 700
    assert not [prompt for prompt in prompts if _MEMORY_STANDING.search(prompt)]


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
        # Remaining misses closed after the token-window rework.
        "Tần số cộng hưởng của mạch LC với L=2mH C=10uF là bao nhiêu",
        "Tính tần số cộng hưởng của mạch",
        "Lấy 1500 chia 12 được bao nhiêu?",
        "1500 chia 12",
        "8 trừ 3 bằng mấy",
        "4 nhân 5",
        "Chia 1500 cho 12 thì được bao nhiêu?",
        "What is the mean of 3, 5 and 7?",
        "Add 15 and 27",
        "Add these up: 3, 4, 5",
        "Điểm trung bình của lớp là bao nhiêu?",
        "Bạn có tính tiền điện giúp mình không",
        "Tính phí giao hàng cho đơn 3kg",
        "Tính điểm trung bình môn toán",
        "Trừ chiết khấu 5% thì còn bao nhiêu tiền?",
        "What are the averages?",
        "Give me the sums per column",
        "Bạn có tính hộ mình tiền điện không",
        "Divide 300 by 4",
        "What is 15 times 4?",
        "Chia đều 300 nghìn cho 4 người",
        "Multiply 12 by 3",
        "Subtract 5 from 20",
        "What is 7 plus 8?",
        "100 divided by 7",
        # Second verification of the rework: averages over read data, amounts with units.
        "Tìm chiều cao trung bình của các học sinh trong bảng.",
        "Tìm lương trung bình của nhân viên trong file vừa đọc.",
        "Cho mình điểm trung bình các môn trong bảng điểm vừa đọc.",
        "Xác định nhiệt độ trung bình tháng 7 từ dữ liệu trên.",
        "Giá trung bình của 5 sản phẩm trong bảng?",
        "Divide $300 by 4 people.",
        "Multiply $12 by 3.",
        "divide 300k by 4",
        "Chia đều hóa đơn 1,2 triệu cho 4 người.",
        "Chia 300k ra 4 người.",
        "Add 15 to 27",
        "Trừ tiền cọc 2 triệu thì còn bao nhiêu?",
        "Trừ chiết khấu thì còn lại bao nhiêu tiền?",
        "Lấy 100 trừ đi 30 còn mấy?",
        "Chia ra mỗi người bao nhiêu?",
        "1.200.000 chia 3",
        # Third verification: differences, products, symbols, splits and value questions.
        "Lương gross 20 triệu, trừ thuế và bảo hiểm thì net là bao nhiêu?",
        "Doanh thu trừ chi phí bằng bao nhiêu?",
        "Trừ chi phí ra thì lãi được bao nhiêu?",
        "Lấy doanh thu trừ đi chi phí trong file",
        "Giá này nhân 3 là bao nhiêu?",
        "Lấy giá trong trang nhân 3 lên",
        "Giá này gấp đôi là bao nhiêu?",
        "Read the invoice and divide the bill by 4",
        "Multiply the price by 3",
        "Subtract the discount from the list price on this page",
        "Split $120 between 4 people",
        "How much does each person pay if we split $120 four ways?",
        "What's 100 - 37?",
        "How much is 45 * 12?",
        "Đọc hóa đơn rồi cho mình biết 1200 + 350 bằng bao nhiêu",
        "Chia đôi tiền phòng 800k",
        "Chia 10 triệu ra làm 4 phần",
        "Chia đôi 500k mỗi người bao nhiêu?",
        "Chia đều thì mỗi người bao nhiêu?",
        "Add 15, 27 and 30",
        "Add 15 and 27 together",
        "Tính đến cuối năm thì tôi có bao nhiêu tiền tiết kiệm nếu gửi 5 triệu mỗi tháng?",
        "Mức lương trung bình trong file là bao nhiêu?",
        "Theo báo cáo, độ khó trung bình là bao nhiêu?",
        "12 nhân 3 rồi trừ 5",
        # Fourth verification: money splits, ratios, differences, listed values, whole expressions.
        "Tiền nhà 6 triệu chia cho 3 người thì mỗi người bao nhiêu?",
        "600k chia 3 người mỗi người bao nhiêu?",
        "1.200.000đ chia 4 người được bao nhiêu",
        "2 triệu rưỡi chia 4 người được bao nhiêu",
        "Doanh thu năm nay gấp mấy lần năm ngoái?",
        "Doanh thu tháng 5 gấp bao nhiêu lần tháng 4?",
        "Theo file, chi phí quý 2 nhiều hơn quý 1 bao nhiêu?",
        "Chi phí quý 2 cao hơn quý 1 bao nhiêu tiền?",
        "Điểm trung bình của 3 môn 8, 7.5 và 9",
        "Cho mình lương trung bình của 5 nhân viên: 10, 12, 15, 20 và 8 triệu",
        "Tìm giá trung bình của các sản phẩm trên trang này",
        "Giá trung bình của các căn hộ trong bài viết",
        "Đọc trang web rồi cho mình giá trung bình mỗi mét vuông",
        "What is the mean of 10, 20 and 30?",
        "What's the mean of 25 and 35?",
        "Give me the mean of 12, 15, 18",
        "Find the mean of 10, 20 and 30",
        "What's the mean of $100 and $250?",
        "How much is each share if we split 1200 evenly among 5?",
        "How much do I owe if rent is $1800 split 3 ways?",
        "How much is $45 split 3 ways?",
        "We need to split 600 between 4 roommates",
        "Read the receipt and tell me how much each of us owes if we split it evenly",
        "Add 120 and 75 for me",
        "Add 120 and 75 please",
        "Add 15 and 27 for me",
        "Chi phí marketing chiếm bao nhiêu phần trăm doanh thu trong file?",
        "What is a 15% tip on $80?",
        "Total recall rate across the five runs?",
        "Tính trung bình cộng của 4, 6 và 8",
        "Trung bình cộng của 4, 6, 8 là bao nhiêu?",
        "Hãy dùng công thức tính lãi kép tính giúp mình 10 triệu trong 3 năm",
        "Read the file.\nThen compute the total.",
        # Rebuild on the earlier base: guarded words give way to values, cues and data references.
        "Giảm 20% cho đơn 500k thì còn bao nhiêu?",
        "15% của 2 triệu là bao nhiêu?",
        "Lấy 1200 trừ đi 350 còn bao nhiêu?",
        "Lấy 250 nhân với 12 được bao nhiêu?",
        "Lương 12 triệu trừ thuế 10% còn bao nhiêu?",
        "Tính từ 1/1 đến hôm nay được bao nhiêu ngày?",
        "Tính phí ship giùm mình đơn 3kg",
        "Tính phí giúp mình được không, đơn 2 triệu",
        "Dùng công thức tính lãi kép tính 50 triệu lãi 6% trong 5 năm",
        "Mức lương trung bình của 3 người 10, 12 và 14 triệu là bao nhiêu?",
        "12 nhân 8 bằng bao nhiêu?",
        "What's the average student's grade in the CSV?",
        "In the table, what is the average student height?",
        "What is the average user session length in the logs?",
        "List the employees with above average salary in the file.",
        "Which rows are below average in the sheet?",
        "What's the total quality score in the sheet?",
        "What is the total line count across these files?",
        "Compare the total cost of ownership of the two options in the doc.",
        "What is 1200 divided by 4?",
        "Add 12, 18 and 30 together",
        # Round-8 verification: total rows, data listed above, expressions, splits, differences.
        "Update the total line with the new numbers",
        "Check whether the total row is correct",
        "Is the total line right? Please recheck the arithmetic.",
        "Fill in the total cells for each column",
        "What should go in the total cell for the expenses above?",
        "Is the total row in the budget sheet adding up correctly?",
        "Recalculate the total row",
        "Work out the total cost of ownership for the two cars I listed above",
        "Estimate the total cost of ownership using the figures above",
        "Find the lump sum I'd need to pay off the loan described above",
        "What did I spend on an average day last month according to my bank statement?",
        "What did I spend on an average day from the receipts below?",
        "What's my average day of spending from the export I pasted?",
        "Write out the total quality score for each supplier listed above",
        "Summarize the expenses and give the percentage each category takes",
        "15 + 27",
        "144 / 12",
        "Can you multiply 12 and 8?",
        "Multiply these two numbers: 23 and 17",
        "Take the price on the page and multiply it by 3",
        "Mean and standard deviation of 4, 8, 15, 16, 23, 42",
        "What is the mean salary in the CSV?",
        "What is the mean temperature in the data I uploaded?",
        "We had dinner for $84, split it evenly among 3 people",
        "How should we split $300 rent between 4 roommates?",
        "What's the difference between 1450 and 980?",
        "How much more is 870 than 640?",
        "What is 1200 divided by 7, rounded to two decimals?",
        "How much is 3 times 450 dollars?",
        "What's the square root of 529?",
        "What's 3/4 of 120?",
        "Can you tally up the votes: yes 34, no 21, abstain 5?",
        "Sum up the points each team scored",
        "Sum up the points the players scored",
        "Tính đến cuối năm thì lãi bao nhiêu?",
        "Bạn có tính tiền điện giúp mình không?",
        "Mình tính giúp bạn tổng 3 khoản này nhé: 10, 20, 30",
        "Tính giúp mình 15% của 2 triệu",
        "Làm sao để tính tổng 12, 15 và 30?",
        "How do I calculate the average of 3, 5 and 7?",
        "Update the total with the new numbers",
        "Rename the file and compute the total of column B",
        "Dịch giúp mình rồi tính tổng các khoản 10, 20, 30",
        "What is the total of the invoice in the file?",
        "Tóm tắt rồi tính tổng doanh thu 3 quý 10, 12 và 15 tỷ",
        "Estimate the total cost of ownership of the laptops I compared above",
        "Figure out the lump sum payout from the pension details above",
        "Can you sum this up? 120 + 340 + 75",
        "Sum it up: 12, 15 and 20.",
        # Round-9 verification: services, requests, values written as words, splits, leads.
        "Dịch vụ: 250 nghìn, phí ship: 30 nghìn, tổng cộng bao nhiêu?",
        "Dịch vụ internet: 250.000đ/tháng, điện 800.000đ. Tổng chi phí mỗi tháng là bao nhiêu?",
        "Mình có ghi lại các khoản chi hôm nay, bạn tính tổng giúp mình được không?",
        "Em tính học phí giúp anh với",
        "Bạn tính học phí giúp mình theo bảng trong file",
        "Đây là bảng điểm của lớp, bạn tính đi",
        "Tính toán biên lợi nhuận của từng sản phẩm trong bảng",
        "Soạn giúp mình bảng giá mới sau khi tăng 8% từ bảng giá cũ đính kèm",
        "Explain your answer and then recalculate the total.",
        "Explain the steps and add up the expenses again.",
        "How should we split the bill between four of us?",
        "How do we split the check evenly among five people?",
        "Rename the total column to Sum, then calculate the average of 4, 8 and 15.",
        "Rename the total column to Grand Total and add 15 and 27.",
        "Compute instance hours for the month from the logs",
        "Giải thích giúp mình: trung bình cộng của năm, bảy và chín là bao nhiêu?",
        "Tổng của mười lăm và hai mươi bảy là gì?",
        "Lấy doanh thu trừ đi chi phí thì kết quả là gì?",
        "How do I work out twenty percent of eighty dollars?",
        "Out of 400 tests, 12% positive. How many positive tests?",
        "Can you work out the mean temperature for the week from the readings above?",
        "Please add these: 1.2, 3.4, 5.6",
        "Divide 1,000 by 8.",
        "Subtract 1,875 from 5,000.",
        "7 x 8",
        "Work out 3.5 * 8.2",
        "What is 25 squared?",
        "Nhân 45 với 12 giúp mình",
        "Trừ chi phí khỏi doanh thu trong bảng để ra lợi nhuận giúp mình",
        "How should the four of us split the bill?",
        "How can we divide the rent among three roommates?",
        "Giảm 30% rồi tăng 30% thì có về giá cũ không?",
        "Tăng 10% hai lần liên tiếp có bằng tăng 21% không?",
        "Tính đến năm 2026, công ty đã hoạt động được bao nhiêu năm nếu thành lập năm 2009?",
        "Tính đến 2030, mỗi tháng gửi 5 triệu thì mình có bao nhiêu tiền?",
        "Viết ra số tiền sau khi giảm 15% cho từng món trong thực đơn đính kèm",
        "What's the total disaster relief spending in the table?",
        "What is the total mess hall cost in the invoice?",
        "Divide the rent of $2,400 among 3 roommates.",
        "Split the $1,200 bonus equally among 8 team members.",
        "Split 750 in a 2:3 ratio.",
        "Work out the difference between the highest and lowest values above.",
        "Tally the yes and no answers in the survey results above.",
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
        # Words that only describe or ask about a charge, a level or a phenomenon.
        "Hiện tượng cộng hưởng là gì?",
        "Tìm mức lương trung bình của lập trình viên ở Việt Nam",
        "Tuổi thọ trung bình của người Nhật?",
        "Học sinh trung bình khá có được xét tuyển không?",
        "Bài viết đánh giá độ khó trung bình của kỳ thi ra sao?",
        "Theo trang này, sản phẩm có tính phí không?",
        "Hóa đơn này có tính VAT không?",
        "Ngân hàng có tính lãi kép không?",
        "Chia sẻ bài viết này",
        "Chia tay người yêu thì nên làm gì",
        "Tất cả trừ khi trời mưa",
        "The mean girl in the movie",
        "What does this word mean?",
        "Tính cách của nhân vật chính",
        "Tính ra là anh ấy đúng",
        "What is AWS Elastic Compute Cloud?",
        "Read about the total war concept",
        "Search for Total Commander download",
        "Tổng khởi nghĩa tháng Tám năm 1945 diễn ra thế nào?",
        "Mean time between failures là gì?",
        "What is mean time to repair?",
        "Chia sẻ 2 file cho 3 người",
        "Dividends of 3 companies",
        # Second verification of the rework: parts, exceptions, edits, names and numbers.
        "Tài liệu này chia thành bao nhiêu chương?",
        "Bài viết chia làm mấy phần?",
        "Trừ Chủ nhật, cửa hàng mở cửa mấy giờ?",
        "Theo tài liệu, công ty có mấy chi nhánh, trừ trụ sở chính?",
        "Chia sẽ cho mình bao nhiêu file?",
        "Add 3 bullet points to the summary.",
        "Please add 2 more slides about pricing.",
        "In the mean time, can you summarise the document?",
        "What is the MTTR (mean time to recover) target in this SLA document?",
        "What does the runbook say about mean time to resolve incidents?",
        "Giải thích hiện tượng cộng hưởng trong chương 3.",
        "Tóm tắt mục 2.1 về cộng hưởng từ.",
        "Explain the mean value theorem from chapter 3.",
        "Tóm tắt bài review iPhone 15 Plus 256 GB.",
        "Divide 3 sections of the report into bullet points.",
        "He came 3 times 2 years ago",
        "Kế hoạch có,tính khả thi không?",
        "Kế hoạch có(tính khả thi) không?",
        # Third verification: parts, MRI, metric names, edits, categories and ratios.
        "Tài liệu chia mấy chương?",
        "Bài này chia ra bao nhiêu phần?",
        "Khóa học chia ra bao nhiêu module?",
        "Vinamilk chia cổ tức mấy đợt trong năm?",
        "Nên chia nhỏ file PDF thành mấy phần?",
        "Hướng dẫn chia ổ cứng thành mấy phân vùng?",
        "Ổ cứng nên chia bao nhiêu GB cho ổ C?",
        "Giải đấu chia bảng thế nào, có bao nhiêu đội?",
        "Lớp chia ra mấy nhóm?",
        "Website chia bao nhiêu mục?",
        "Chia mấy file ra cho gọn?",
        "Chụp cộng hưởng từ mất bao nhiêu tiền?",
        "Bệnh viện Bạch Mai chụp cộng hưởng từ giá bao nhiêu?",
        "Hiện tượng cộng hưởng có mấy loại?",
        "Sự cộng hưởng giữa hai thương hiệu mang lại bao nhiêu lợi ích?",
        "What is the MTTR (mean time to resolution) in this incident report?",
        "What is the mean time to mitigation stated in the postmortem?",
        "Summarize the section on mean time to identify (MTTI)",
        "What does the doc say about mean time to acknowledgment?",
        "Explain MTBF (mean time before failure) from the datasheet",
        "What is the mean time to first failure in the spec?",
        "Read the SRE doc and explain mean time to remediate",
        "What is the mean of this sentence in the article?",
        "What is the mean of 'serendipity'?",
        "Add 10 to 15 keywords to the blog post",
        "Add 2 to 3 sentences of context to the intro",
        "Add 3 to 5 examples per section",
        "Add 3, 5 and 7 bullet points",
        "Add 1 and 2 to the list",
        "Theo tài liệu, rủi ro ở mức trung bình nghĩa là gì?",
        "Theo báo cáo, độ khó trung bình là gì?",
        "Trong file, học sinh nào xếp loại trung bình?",
        "Liệt kê các học sinh xếp loại trung bình trong danh sách",
        "Theo bảng, sản phẩm nào có mức rủi ro trung bình?",
        "Mức độ ưu tiên trung bình trong báo cáo được định nghĩa thế nào?",
        "Em học lực trung bình thì nên chọn ngành gì?",
        "Tìm căn hộ phân khúc trung bình ở Hà Đông",
        "Tìm phim có điểm IMDb trên trung bình",
        "Laptop tầm trung bình giá rẻ nào đáng mua?",
        "Show the 5 times 5 matrix from the page",
        "I need 2 plus 1 tickets for the show, which seats are left?",
        "Summarize chapters 3 minus 1",
        "chia se 2 file cho 3 nguoi",
        "Chia xẻ 2 file cho 3 người",
        "Màn hình 16 chia 9 là gì?",
        "Tỉ lệ 2 chia 3 trong ảnh có ý nghĩa gì?",
        "Theo quy chế, khối 10 chia 4 lớp chuyên phải không?",
        "Ngoài ra, trừ khi có thay đổi, còn mấy người chưa đăng ký theo danh sách?",
        "Theo luật, mức giảm trừ 11 triệu áp dụng cho bao nhiêu người phụ thuộc?",
        "Tính đến nay công ty có bao nhiêu nhân viên?",
        "Từ 2024-2025 có bao nhiêu sự kiện?",
        "Ngày 1/1 có mấy chuyến bay?",
        # Fourth verification: ranges, scores, sizes, partitions, methods, lookups and idioms.
        "Phòng 2 - 3 người giá bao nhiêu một đêm?",
        "Trẻ 6 - 12 tuổi vé bao nhiêu?",
        "Xe 4 - 7 chỗ thuê bao nhiêu tiền một ngày?",
        "Tuyển nhân viên 1 - 2 năm kinh nghiệm lương bao nhiêu?",
        "Tour 3 ngày 2 đêm, nhóm 4 - 6 người giá bao nhiêu?",
        "Tỉ số trận đấu là 2 - 1.",
        "Tóm tắt trận đấu, tỉ số 3 - 0",
        "Đọc từ dòng 10 - 20.",
        "Tóm tắt slide 5 - 8.",
        "Đọc trang 3 - 5 và 7 - 9",
        "Giờ mở cửa: 8 - 17, thứ 2 đến thứ 6",
        "Hội thảo diễn ra ngày 12 - 15.",
        "Tìm hình nền 1920 x 1080",
        "Hồ sơ cần mấy ảnh 3 x 4?",
        "Tấm thảm 2 x 3 m làm bằng chất liệu gì?",
        "Sản phẩm được đánh giá 4.5 / 5.",
        "Combo 1 + 1 giá bao nhiêu?",
        "Chia đoạn 3 thành 2 đoạn ngắn hơn",
        "Chia chương 2 thành 3 phần nhỏ",
        "Chia file 300 trang thành 3 file",
        "Chia ổ cứng 500 GB thành 2 phân vùng",
        "Chia 2 file này cho 3 bạn trong nhóm",
        "Tài liệu chia đều thành mấy chương?",
        "Giáo trình chia đều thành bao nhiêu bài?",
        "Lớp chia đều thành mấy nhóm theo quy định?",
        "Bài này hướng dẫn cách tính lãi kép như thế nào?",
        "Tài liệu nói gì về cách tính lương hưu?",
        "Công thức tính diện tích hình tròn là gì?",
        "Chương 3 nói về phép cộng phân số như thế nào?",
        "Tài liệu có nhắc đến trung bình cộng không?",
        "Tóm tắt báo cáo tài chính: doanh thu tăng 12% so với cùng kỳ",
        "Liệt kê các sản phẩm giảm giá 30% trên trang",
        "Cần gấp năm nay có bao nhiêu ngày nghỉ lễ?",
        "Giao gấp ba đơn hàng này, phí ship bao nhiêu?",
        "Vi khuẩn nhân lên bao nhiêu lần trong 1 giờ theo tài liệu?",
        "Theo điều lệ, lợi nhuận được chia cho mỗi cổ đông bao nhiêu?",
        "Trừ anh Nam ra thì còn mấy người chưa nộp báo cáo?",
        "Có bao nhiêu người cao hơn 1m8 trong danh sách?",
        "Summarize slides 3 - 7.",
        "The game ended 2 - 0. Write a short recap.",
        "Resize the image to 1920 x 1080.",
        "Bench press 5 x 5, then summarize my log",
        "Merge slides 4 + 5.",
        "Our office is open 9 - 5, Monday to Friday. Update the footer.",
        "Translate lines 10 - 20.",
        "Answer questions 1 - 5.",
        "Final score 3 - 1. Write the match report",
        "What is the 2024 - 2025 budget?",
        "What is the 1920 x 1080 resolution called?",
        "What is a 2 x 4?",
        "How much does the 2 + 1 combo cost at this restaurant?",
        "What is the 9 - 5 schedule?",
        "What's new in Python 3.11 + 3.12?",
        "What does 1 + 1 = 3 mean in this slogan?",
        "Split the amount column into two columns",
        "Split the rent clause into two paragraphs",
        "Split the total row into separate lines",
        "What is Greenwich Mean Time?",
        "What time is it in Greenwich Mean Time?",
        "Summarize the total quality management chapter",
        "Explain the total cost of ownership concept from the article",
        "What is a total function in math?",
        "I'm a total beginner, explain Python",
        "The total eclipse was amazing, write a poem",
        "Explain total internal reflection",
        "Summarize Total Recall",
        "Can you sum it up?",
        "Sum it up in two sentences",
        "What is a lump sum payment?",
        "Is this essay above average?",
        "Write a story about an average day",
        "What does a percent sign mean in a URL?",
        "What is the mean temperature in Hanoi in July?",
        "What is the mean price of a house in Seattle?",
        "What is the mean of all this?",
        "Split it into two paragraphs",
        "Màn hình 4K giá bao nhiêu?",
        "Gạch 60 nhân 60 giá bao nhiêu?",
        "Tóm tắt mức lương trung bình ngành IT",
        "Học sinh trung bình nên học gì?",
        "Mức khó trung bình phù hợp với ai?",
        "Dịch vụ này có tính phí không?",
        "Hiện tượng cộng hưởng là gì?",
        "Tính đến nay công ty đã hoạt động bao lâu?",
        "Chia sẻ bài viết này cho 3 người",
        "What's the total quality management approach?",
        # Round-8 verification: table edits, idioms, certainty, how-tos, definitions, code,
        # intentions, mentions and percentages that are only reported.
        "Rename the total column to Grand Total",
        "Sort the table by the total column",
        "Delete the average column from the table",
        "Rename the total row to Grand Total",
        "I'm a total noob at Python, explain loops",
        "That meeting was a total waste of time",
        "This is total nonsense, rewrite it",
        "Give my resume a total makeover",
        "Great discussion, can you sum it all up in a few sentences?",
        "Sum it all up in 3 bullets",
        "In sum, the report says sales are flat. Draft a reply.",
        "Is it safe to carry a large sum of money abroad?",
        "I'm 100 percent sure I locked the door",
        "I'm 100% sure I locked the door",
        "I agree a hundred percent with you",
        "I'm not 100% convinced, give me more arguments",
        "What is URL percent-encoding?",
        "Explain how a percent-done progress bar works",
        "How do I write a compute shader in Vulkan?",
        "What is CUDA compute capability?",
        "Explain AWS compute savings plans",
        "What does SUM do in Excel?",
        "How to calculate a percentage in Excel?",
        "On average I drink two coffees a day, is that too much?",
        "Phép cộng phân số lớp 4 dạy thế nào?",
        "Hướng dẫn mình làm phép cộng có nhớ cho con lớp 2.",
        "Viết bài giới thiệu sản phẩm giảm giá 30% dịp Black Friday.",
        "Soạn tin nhắn thông báo khuyến mãi giảm 20%.",
        "Dịch sang tiếng Anh: Giảm giá 10% cho khách hàng thân thiết.",
        "Dịch đoạn này sang tiếng Anh: tổng doanh thu tăng mạnh.",
        "Tóm tắt báo cáo tài chính quý 2: doanh thu tăng 12%.",
        "Mình tính nghỉ việc, bạn khuyên gì?",
        "Mình đang tính mua xe máy, nên chọn loại nào?",
        "Bạn có tính đi du lịch Tết này không?",
        "Có phải tính phí khi rút tiền ATM khác ngân hàng không?",
        "Tổng đài 1900 có tính phí không?",
        "Phí giao hàng có tính vào tổng không?",
        "Phần trăm là gì, giải thích cho trẻ lớp 4.",
        "Tính toán lượng tử là gì?",
        "Mình chắc chắn 100% sẽ đến.",
        "Vì sao lạm phát tăng 4%?",
        "Làm sao để cộng hai cột trong Excel?",
        "Tính đến năm 2025, dân số Việt Nam là bao nhiêu?",
        "Tính khả thi của dự án này thế nào?",
        "Bài viết này có đề cập đến doanh thu trung bình ngành không?",
        "Bài viết nói gì về tỷ lệ lạm phát 4%?",
        "Trong tài liệu có nhắc đến tỷ lệ 15% không?",
        "Pin còn 20% thì có nên sạc không?",
        "Cổ phiếu giảm 7% hôm nay vì sao?",
        "Hàm SUM trong Excel dùng thế nào?",
        "How does the SUM function work in SQL?",
        "Write a SQL query to sum sales by region",
        "Fix my code: the total variable is always zero",
        "Giải thích ý nghĩa của trung vị và trung bình.",
        "Tính sao giờ, mình lỡ hẹn rồi.",
        "What should I wear on an average winter day in Oslo?",
        "Tóm tắt báo cáo: doanh thu tăng 12%, lợi nhuận tăng 8%.",
        "What does the mean score column in the file mean?",
        "Define the mean of the data in statistics.",
        # Round-9 verification: dates, phone numbers, kinds compared, verbs "mean", code,
        # opinions, formatting edits, tips and mentions.
        "What's the difference between 32 and 64 bit Windows?",
        "What is the difference between 2 and 4 stroke engines?",
        "Explain why the square root of 2 is irrational.",
        "How do I multiply a matrix by 2 in NumPy?",
        "How do I multiply a column by 10 in Excel?",
        "Multiply the font size by 2 in the heading",
        "What does 'churn' mean in this table?",
        "What does N/A mean in the spreadsheet?",
        "2024-12-04",
        "Tóm tắt biên bản họp ngày\n04/12/2026",
        "Liên hệ mình qua số\n0901-234-567",
        "24/7",
        "What happened on 9/11 of 2001?",
        "Is it fair to split the bill between 4 friends if one didn't drink?",
        "Is it rude to split the bill on a first date?",
        "I'm a total beginner, can you explain the spreadsheet I uploaded?",
        "Summarize the article about the percentage of remote workers",
        "What is the difference between mean and mode?",
        "What is the difference between mean and median?",
        "What are mean and variance in statistics?",
        "The variance of 5 minutes is acceptable, right?",
        "Fix the alignment of the total row",
        "Fill the total row with light gray",
        "Check the spelling in the total row",
        "Move the totals row to the top of the table.",
        "Compare compute instances on AWS and Azure",
        "Write SQL to get the average salary per department.",
        "Viết hàm tính tổng trong JavaScript cho mảng số nguyên trong file data.json",
        "Trong báo cáo có đề cập đến chi phí trung bình mỗi khách hàng không?",
        "Mẹo tiết kiệm 10% thu nhập mỗi tháng là gì?",
        "Viết caption cho bài đăng: Sale 50% toàn bộ cửa hàng, chỉ 3 ngày",
        "Pin laptop còn 15% nên làm gì để kéo dài thời gian sử dụng?",
        "Vì sao người ta dùng phần trăm thay vì phân số?",
        "Hàm AVERAGE và MEDIAN khác nhau thế nào?",
        "Tại sao lạm phát năm nay lại cao hơn trung bình?",
        "On average I spend $50 a week on food, is that a lot?",
        "I'm going to calculate my taxes tomorrow, remind me.",
        "What is 9/11?",
        "What is 4-3-3?",
        "What is 7/11?",
        "What's 24/7?",
        "What is a weighted average?",
        "Format the sum column as currency.",
        "Make the average row green.",
        "He's a man of average height.",
        "In total honesty, I didn't like the movie.",
        "I'm 50% done with the project, help me finish the rest of the outline.",
        "Rename the sum variable to total in my code.",
        "What is the formula to calculate the area of a circle?",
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
        # Long words and long runs of negation fillers, where a reading window must not grow
        # with the run ("cần" is itself a request verb, so every word is checked).
        "tạo file word " + "a" * 10000 + " ",
        "không " + "cần " * 5000 + "tạo file word ",
        "cần ",
        "đừng need to ",
        "tạo ",
        # One long word holding many matches, numbers joined without spaces, and long runs
        # around a level word, a "chia ... cho" or a reported-speech verb.
        "tạo,",
        "csv,",
        "make,csv,",
        "cần,",
        "a" * 100000 + " " + "tạo," * 40000,
        " " * 100000 + "x " + "tạo," * 30000,
        "1,",
        "1.",
        ",".join(str(10 + i % 90) for i in range(80000)),
        "mức trung bình ",
        "chia 1 " + "a" * 200000,
        "bảo" + " " * 200000 + "x hãy nhớ",
        "hướng dẫn " + "a" * 100000 + " " + "xuất csv," * 10000,
        # Repeated question tail words, "trừ" before a remainder, long spaces before a yes/no
        # end, and glued compute nouns inside one word.
        "hả ",
        "nhỉ bạn ",
        "mấy " + "trừ x " * 50000,
        "trung bình không" + " " * 200000 + "x",
        "có tính phí không" + " " * 200000 + "x",
        "compute-ệ,",
        "chia " + "1," * 100000,
        "cộng hưởng " * 20000 + " mấy",
        "add " + "1," * 30 + "x ",
        " " * 131072 + "a nhớ hộ " * 16000,
        # Round 8: one long run of digits after a summary lead (a percent search from every
        # digit took about 1000 s).
        "list " + "1" * 200000,
        "tóm tắt " + "1" * 200000,
        "viết " + "1," * 100000,
        "Dịch " + "a" * 200000 + ":",
        "rename the total column to " + "x" * 200000,
        "15 + " * 40000,
        "multiply " * 25000,
        "the total row " * 18000,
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

    text = (seed * (262144 // len(seed) + 1))[:262144]
    for detector in (compute_intent, creation_intent, memory_intent, memory_fact):
        started = time.monotonic()
        detector(text)
        assert time.monotonic() - started < 10, detector.__name__


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("đừng" + " " * 400 + "tạo file word", []),
        ("không" + " cần" * 120 + " tạo file word", []),
        ("không cần" + " cần" * 50 + "  tạo file word", []),
        ("hướng dẫn dùng https://example.com/" + "a" * 400 + " xuất file csv", []),
        ("how to use https://example.com/" + "a" * 400 + " export csv", []),
        ("tạo file word" + " " * 400 + "này", []),
        ("tạo file word" + " " * 397 + "nàyx", ["doc.create_docx"]),
        ("vẽ ảnh" + " " * 400 + "này", ["image.generate"]),
        ("tạo ảnh" + " " * 400 + "này", []),
        ("xin chào\nđừng" + " " * 401 + "tạo file excel\nok", []),
        ("không need to tạo file word", []),
        ("không need tạo file word", ["doc.create_docx"]),
        ("không need  to tạo file word", ["doc.create_docx"]),
        ("no need to tạo file word", []),
        ("no  need to tạo file word", ["doc.create_docx"]),
        ("(không cần tạo file word", []),
        ("xkhông tạo file word", ["doc.create_docx"]),
        ("không,cần tạo file word", ["doc.create_docx"]),
        ("đừng need to want to have to to me tạo file word", []),
        ("đừng need want tạo file word", ["doc.create_docx"]),
        ("can  not make a word file", []),
        # A long word or space run is cut before the check reads it, keeping its last letters.
        ("hướng dẫn " + "a" * 400 + ",tạo file word", []),
        ("a" * 400 + ",tạo file word", ["doc.create_docx"]),
        ("x" * 300 + ",cách tạo file word", []),
        ("x" * 300 + ",cáchx tạo file word", ["doc.create_docx"]),
        ("a" * 300 + " export my" + " " * 20 + "file word", []),
        ("a" * 300 + " export the" + " " * 20 + "file word", ["doc.create_docx"]),
        ("a" * 300 + " how to" + " " * 300 + "make a csv file", []),
        ("a" * 300 + " how  " + "b" * 300 + " make a csv file", ["file.create_csv"]),
    ],
)
def test_checks_before_a_verb_read_the_whole_prefix_however_long(text, expected):
    """Final verification: a 400-character reading window let a long URL or long spaces hide
    a how-to or a negation. The checks must match reading the whole text before the verb."""
    from src.application.services.creation_intent import creation_intent

    assert sorted(creation_intent(text)) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("bảo" + " " * 400 + "hãy nhớ mang ô", False),
        ("he told me to" + " " * 400 + "please remember my name", False),
        ("mẹo," + " " * 400 + "nhớ giúp tôi số này", True),
        ("tôi muốn bạn" + " " * 400 + "nhớ giúp tôi số này", True),
        ("đừng" + " " * 400 + "hãy nhớ tên tôi", False),
        ("cách " + "x" * 400 + " hãy nhớ tên tôi", False),
        ("x" * 300 + " bảo" + " " * 300 + "hãy nhớ mang ô", False),
        ("a" * 300 + ", nhớ giúp tôi số này", True),
    ],
)
def test_memory_checks_read_the_whole_prefix_however_long(text, expected):
    from src.application.services.creation_intent import memory_intent

    assert memory_intent(text) is expected


@pytest.mark.parametrize(
    "sentence",
    [
        "Bạn nhớ tên tôi không",
        "nhớ giúp mình nhé",
        "Tên tôi là gì vậy bạn ơi ...",
        "gì. vậy",
        "ngôi sao",
        "ngôi  sao",
        "(gì",
        "xgì",
        "hả hả hả",
        "nhớ hả x",
        "bao nhiêu",
        "bao  nhiêu",
        "What ơi !",
        "Ơi",
        "",
        "  ",
    ],
)
def test_question_tail_check_matches_the_tail_pattern(sentence):
    """Final verification: MEMORY_TAIL searched as a regex was quadratic on "hả hả ... x"; the
    backwards check must give the regex's answer."""
    from src.application.services import creation_intent

    assert creation_intent._ends_as_question(sentence) is bool(
        creation_intent._MEMORY_TAIL.search(sentence)
    )


@pytest.mark.parametrize(
    "text",
    [
        "Soạn thông báo thay đổi giờ mở cửa thư viện từ 2/1, mở từ 7 rưỡi đến 17 giờ, ra file word",
        "Tạo giấy mời sinh nhật con gái 5 tuổi lúc 5 giờ chiều chủ nhật tuần sau, file word",
        "Viết thư cho phụ huynh giải thích lý do nhà trường đổi lịch học buổi chiều, file word",
        "Lập chương trình văn nghệ cuối năm cho trường mầm non, file word",
        "soan thong bao thay doi gio mo cua thu vien tu ngay 2 thang 1, mo tu 7 ruoi den 17 gio, "
        "ra file word",
    ],
)
def test_a_long_request_that_ends_in_the_file_type_gets_the_tool(text):
    """Measured 2026-12-27: past 60 characters no tool was offered (ADR-233)."""
    assert creation_intent(text) == {"doc.create_docx"}


@pytest.mark.parametrize(
    "text",
    [
        "Tạo cho tôi một đoạn giải thích ngắn gọn về cách chia sẻ tài liệu giữa nhiều người "
        "trong file word",
        "Viết chương trình python đọc dữ liệu từ nhiều nguồn rồi tổng hợp lại, file excel",
        "Viết chương trình xuất dữ liệu ra file excel",
        "Soạn thông báo nghỉ tết cho nhân viên toàn công ty trong năm nay, không cần file word",
        "Tóm tắt giúp tôi nội dung bản hợp đồng thuê nhà mà tôi đã gửi hôm qua, file word",
    ],
)
def test_a_long_message_about_a_file_type_gets_no_tool(text):
    assert not creation_intent(text)
