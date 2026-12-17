"""X tools from the owner's own send/delete words (ADR-213 §28).

Owner 2026-12-17 ("Nới từ khóa X"): a natural request such as "chuyển tệp … trên google
drive vào thùng rác" offered no trash tool, because X tools came only from contiguous
keyword phrases. A send/delete verb with its object, on a turn that already signals that
service, now offers the X tool and the read tool that finds its id. Every call still
waits for the owner's card (tests/test_google_owner_approval.py).
"""

import pytest

from src.application.services.connectors import signaled, x_requested, fold
from tests.test_google_tools import FakeGoogle, runtime_for
from tests.test_google_write_tools import X_TOOLS, full_runtime

DOC = "https://docs.google.com/document/d/1HZzGBJSnbcRsCnUYl7L6r1pQOOjB9Xc1/edit"


def offered(text, limit=3):
    return signaled(full_runtime(FakeGoogle()).manifest, text, limit)


@pytest.mark.parametrize(
    "text, x_tool, finder",
    [
        # Regression (live 2026-12-17): no trash tool for this phrasing.
        (
            "Chuyển tệp 'Aevra P8 e2e doc' trên google drive vào thùng rác.",
            "google.drive.trash",
            "google.drive.search",
        ),
        (
            "xóa giúp tôi tệp báo cáo cũ trên google drive",
            "google.drive.trash",
            "google.drive.search",
        ),
        (
            "move the old report on google drive to the trash",
            "google.drive.trash",
            "google.drive.search",
        ),
        (
            "delete the file budget.xlsx from my drive",
            "google.drive.trash",
            "google.drive.search",
        ),
        (
            "Hủy cuộc họp chiều mai trên lịch google",
            "google.calendar.delete_event",
            "google.calendar.list",
        ),
        (
            "xóa giúp tôi lịch họp 3 giờ chiều nay trong google calendar",
            "google.calendar.delete_event",
            "google.calendar.list",
        ),
        (
            "cancel the meeting tomorrow in google calendar",
            "google.calendar.delete_event",
            "google.calendar.list",
        ),
        (
            "Gửi email cho an@example.com qua gmail: họp lúc 3h",
            "google.gmail.send",
            None,
        ),
        ("gửi cho An một email qua gmail nói là mai nghỉ", "google.gmail.send", None),
        ("send an email to bob@example.com via gmail", "google.gmail.send", None),
        ("Gửi luôn bản nháp vừa tạo trong gmail", "google.gmail.send_draft", None),
    ],
)
def test_a_send_or_delete_request_offers_its_x_tool_and_its_finder(
    text, x_tool, finder
):
    names = offered(text)
    assert x_tool in names, (text, names)
    if finder is not None:
        # The read tool that finds the id comes first, so even two slots fit both.
        assert offered(text, 2) == (finder, x_tool), (text, offered(text, 2))
    # One X intent offers one X tool.
    assert [name for name in names if name in X_TOOLS] == [x_tool]


def test_a_google_link_stands_for_the_file():
    names = offered(f"xóa {DOC} giúp tôi")
    assert "google.drive.trash" in names and "google.docs.read" in names


@pytest.mark.parametrize(
    "text",
    [
        # Read-only, negated or past tense, with the service signaled.
        "Tìm thư tôi đã gửi cho An tuần trước trong gmail",
        "Ai gửi thư cho tôi hôm qua trong gmail?",
        "thư gmail gửi đến tôi sáng nay nói gì",
        "Soạn thư trả lời trong gmail nhưng đừng gửi",
        "Tìm các tệp trong thùng rác trên google drive",
        "Những tệp nào đã bị xóa trên drive?",
        "who sent me the invoice email in gmail",
        "draft a reply in gmail but don't send it",
        "list the files in the trash on google drive",
        "Tôi bỏ lỡ cuộc họp hôm qua, xem lịch google giúp",
        "cuộc họp nào đã bị hủy trong lịch google tuần này",
        # An edit inside a document is not a request to trash the file.
        f"xóa đoạn đầu trong tài liệu {DOC}",
        f"xóa dòng 'cũ' trong {DOC}",
        "xóa slide 3 trong google slides",
        # No service signaled: no connector tool at all, X included.
        "gửi email cho An nói mai nghỉ",
        "xóa tệp tạm trong repo",
        "hủy cuộc họp chiều mai",
        "send email với smtp python",
    ],
)
def test_no_x_tool_without_a_send_or_delete_request_on_a_signaled_service(text):
    names = offered(text)
    assert not set(names) & set(X_TOOLS), (text, names)


def test_without_the_destructive_opt_in_nothing_changes():
    manifest = runtime_for(FakeGoogle(), allow_actions=True).manifest
    for text in (
        "Chuyển tệp báo cáo trên google drive vào thùng rác.",
        "Gửi email cho an@example.com qua gmail",
        "Hủy cuộc họp chiều mai trên lịch google",
    ):
        assert not set(signaled(manifest, text, 3)) & set(X_TOOLS)


def test_a_named_x_phrase_narrows_the_inferred_ones_out():
    # "xóa tệp drive" names drive.trash; "gửi email" alone must not add gmail.send.
    names = offered("xóa tệp drive báo cáo cũ rồi gửi email báo cho gmail của tôi")
    assert [name for name in names if name in X_TOOLS] == ["google.drive.trash"]


def test_the_send_draft_intent_shadows_the_send_intent():
    assert x_requested(fold("gửi thư nháp hôm qua trong gmail")) == {"gmail.send_draft"}


def test_links_and_other_urls_never_carry_a_verb():
    # A verb inside a URL path is not the owner's word.
    names = offered("tóm tắt https://example.com/delete-file trên google drive")
    assert not set(names) & set(X_TOOLS)


# Review round 1 (ADR-213 §28.1): phrases that offered a wrong X tool.
@pytest.mark.parametrize(
    "text",
    [
        # Questions, hypotheticals, advice and how-to.
        "Có nên gửi email này cho sếp không? (gmail)",
        "Nếu tôi gửi email cho khách bây giờ thì có muộn không, kiểm tra gmail giúp",
        "Làm sao để gửi email hẹn giờ trong gmail?",
        "How do I send an email later in gmail?",
        "What happens if I send a draft from gmail twice?",
        "Nếu tôi hủy cuộc họp chiều mai thì ai bị ảnh hưởng? xem lịch google",
        "Có nên hủy cuộc họp với khách trên lịch google không",
        "Hướng dẫn tôi cách xóa sự kiện lặp lại trong google calendar",
        "Should I cancel the meeting with Alex? check google calendar",
        "Nếu tôi xóa tệp này trên google drive thì có lấy lại được không?",
        "Cho tôi biết tệp nào nên đưa vào thùng rác trên google drive",
        "Which files on google drive should I move to trash? just list them",
        # The past, recoveries and failures.
        "Hôm qua tôi gửi email cho An lúc mấy giờ? xem gmail",
        "Tôi gửi thư cho chị Mai hôm thứ hai rồi, tìm trong gmail giúp",
        "In gmail, did I send the email to Alex yesterday?",
        "Kiểm tra gmail, khách có gửi email lại không?",
        "Anh Tuấn hủy cuộc họp rồi, cập nhật lịch google giúp tôi phần ghi chú",
        "Tôi lỡ xóa tệp báo cáo trên google drive, khôi phục được không",
        "Hôm qua tôi xóa tệp nào trên google drive?",
        "Lỡ chuyển tệp vào thùng rác google drive, lấy lại giúp tôi",
        "Tìm tệp vừa chuyển vào thùng rác trên google drive",
        "Which file did I move to trash on google drive yesterday?",
        "Undo the move to trash on google drive",
        "Gmail không gửi được email cho An, lỗi gì vậy?",
        "gmail can't send the email, why?",
        # Quoted words are titles or someone else's words.
        'Sếp bảo "gửi email cho khách ngay" — tóm tắt yêu cầu này trong gmail giúp tôi',
        'Tìm trong gmail thư có chữ "send the draft"',
        'Tóm tắt tài liệu "Quy trình xóa tệp" trên google drive',
        'Soạn nháp gmail nhắc An "nhớ xóa tệp cũ trên google drive"',
        'Add an event called "cancel meeting room booking" to google calendar',
        # Part of a linked document, not the file.
        f"Remove the file list table from {DOC}",
        f"Delete all the document comments in {DOC}",
        f"Xóa các tài liệu tham khảo cuối {DOC}",
        f"Xóa giúp tôi tài liệu đính kèm trong mục 3 của {DOC}",
        # The owner's own plan, or another place.
        "Tôi sẽ tự gửi email cho An, chỉ tìm thư cũ trong gmail",
        "I'll send the email myself, just search gmail",
        "Xóa tệp tạm trên máy tính rồi tìm báo cáo trên google drive",
    ],
)
def test_questions_the_past_quotes_and_document_parts_offer_no_x_tool(text):
    names = offered(text)
    assert not set(names) & set(X_TOOLS), (text, names)


@pytest.mark.parametrize(
    "text, x_tool",
    [
        ("gửi cho anh Tuấn một email qua gmail báo họp lúc 3h", "google.gmail.send"),
        ("gửi cho anh Nguyễn Văn An một email qua gmail", "google.gmail.send"),
        ("gửi cho mình một email nhắc việc qua gmail", "google.gmail.send"),
        ("send a quick email to my boss with gmail", "google.gmail.send"),
        ("can you email bob@example.com via gmail that I'm late", "google.gmail.send"),
        ("trả lời email của anh Nam trong gmail giúp em", "google.gmail.send"),
        ("gui email cho an@example.com qua gmail", "google.gmail.send"),
        ("gửi luôn email nháp trong gmail đi", "google.gmail.send_draft"),
        ("send my gmail draft to bob now", "google.gmail.send_draft"),
        ("cancel my 3pm meeting on google calendar", "google.calendar.delete_event"),
        (
            "remove my dentist appointment from google calendar",
            "google.calendar.delete_event",
        ),
        (
            "cancel tomorrow's standup in my google calendar",
            "google.calendar.delete_event",
        ),
        ("xóa lịch 3h chiều mai trên google calendar", "google.calendar.delete_event"),
        ("huy cuoc hop chieu mai tren google calendar", "google.calendar.delete_event"),
        ("xóa event họp team trên gcal", "google.calendar.delete_event"),
        ("hủy cuộc họp chiều mai trên gg calendar", "google.calendar.delete_event"),
        (
            "Bạn hủy giúp tôi cuộc họp chiều mai trên lịch google được không?",
            "google.calendar.delete_event",
        ),
        ("xóa file báo cáo trên gg drive", "google.drive.trash"),
        ('xóa "Aevra P8 e2e doc" trên google drive', "google.drive.trash"),
        ("delete report.pdf from google drive", "google.drive.trash"),
        ("xóa ảnh chụp màn hình trên google drive", "google.drive.trash"),
        ("chuyển file báo cáo trên google drive sang thùng rác", "google.drive.trash"),
        ("move the report on google drive to the bin", "google.drive.trash"),
        (
            "please put the file draft.pdf in google drive in the trash",
            "google.drive.trash",
        ),
        (
            "Tìm báo cáo Q3 trên google drive rồi chuyển nó vào thùng rác",
            "google.drive.trash",
        ),
    ],
)
def test_natural_send_and_delete_phrasings_fit_in_two_slots(text, x_tool):
    names = offered(text, 2)
    assert x_tool in names, (text, names)


@pytest.mark.parametrize(
    "text",
    [
        f"xóa {DOC}",
        f"xoá tài liệu {DOC} đi",
        f"cho tài liệu {DOC} vào thùng rác nhé",
        "trash https://drive.google.com/file/d/abc/view",
    ],
)
def test_a_linked_file_needs_no_finder_and_keeps_its_trash_tool(text):
    names = offered(text, 2)
    assert "google.drive.trash" in names, (text, names)
    assert "google.drive.search" not in names, (text, names)


@pytest.mark.parametrize(
    "text, x_tool, finder",
    [
        (
            "xóa sự kiện google họp nhóm ngày mai",
            "google.calendar.delete_event",
            "google.calendar.list",
        ),
        (
            "xóa tệp drive tên kế hoạch 2026",
            "google.drive.trash",
            "google.drive.search",
        ),
    ],
)
def test_a_named_x_tool_brings_its_finder(text, x_tool, finder):
    assert offered(text, 2) == (x_tool, finder), (text, offered(text, 2))


def test_long_messages_are_read_in_linear_time():
    import time

    manifest = full_runtime(FakeGoogle()).manifest
    for text in ("a" * 260_000, "gửi " * 60_000, "xóa tệp " * 30_000, "'a " * 80_000):
        started = time.monotonic()
        x_requested(fold(text))
        signaled(manifest, text + " gmail", 3)
        assert time.monotonic() - started < 5, len(text)


def test_without_the_approval_path_only_read_tools_take_the_slots():
    manifest = full_runtime(FakeGoogle()).manifest
    text = "Chuyển tệp báo cáo trên google drive vào thùng rác."
    names = signaled(manifest, text, 3, effects=frozenset({"R"}))
    assert names and all(manifest.get(name).effect == "R" for name in names)


# Review round 2 (ADR-213 §28.2): an instruction is a clause that opens with its verb.
@pytest.mark.parametrize(
    "text",
    [
        "xóa lịch sử chat của mình đi",
        "hủy lịch khám răng ở nha khoa giúp mình soạn tin nhắn",
        "email của sếp trong gmail nói gì",
        "email mới nhất trong gmail là của ai",
        "Email cho An qua gmail đã gửi xong. Giờ tìm thư của Bình.",
        "viết nháp trả lời email của sếp trong gmail",
        "tóm tắt và trả lời email của anh Nam trong gmail, soạn nháp thôi",
        "help me reply to this email in gmail, just draft it first",
        "phản hồi email của khách trong gmail nên viết thế nào",
        "email nào trong gmail tôi chưa trả lời",
        "Bạn gửi email cho An qua gmail chưa",
        "bạn xóa tệp báo cáo trên google drive chưa",
        "gửi email cho An trong gmail xong chưa",
        "aevra gửi email qua gmail dc ko",
        "Bạn gửi email qua gmail được không, hay chỉ soạn nháp được thôi?",
        "Can you delete files on google drive?",
        "Kiểm tra lịch google xem cuộc họp nào có thể hủy",
        "Hôm qua mình gửi email cho An trong gmail, tìm lại giúp",
        "mình hủy cuộc họp trên lịch google rồi nhé",
        "Hôm qua bạn xóa tệp báo cáo trên google drive. Giờ nó ở đâu?",
        "Tôi muốn gửi email cho An qua gmail nhưng chưa biết viết gì, gợi ý giúp",
        "Gửi email cho An qua gmail. À mà thôi, đừng gửi.",
        "xóa file trên drive D giúp tôi",
        "đưa ra danh sách tệp vào thùng rác trên google drive tháng này",
        "tìm báo cáo trên google drive, bỏ qua những tệp đã vào thùng rác",
        "send me a list of the files in the trash on google drive",
        "Trash trên google drive có gì",
        "xóa 3 ảnh cuối trong tài liệu trên google drive",
        "xóa ảnh khỏi tài liệu báo cáo trên google drive",
        "remove the images from the doc on google drive",
        "xóa mô tả của sự kiện trên google calendar",
        "xóa link meet khỏi cuộc họp trên lịch google",
        "hủy lặp lại cho sự kiện họp tuần trên google calendar",
        "Dịch email này sang tiếng Anh rồi lưu nháp trong gmail: Chào anh, em đã nhận "
        "báo giá. Anh gửi email xác nhận cho em trước thứ sáu nhé.",
    ],
)
def test_reports_questions_plans_and_parts_offer_no_x_tool(text):
    names = offered(text)
    assert not set(names) & set(X_TOOLS), (text, names)


@pytest.mark.parametrize(
    "text, x_tool",
    [
        ("gửi email báo lỗi cho An qua gmail", "google.gmail.send"),
        ("gửi email xin lỗi khách qua gmail", "google.gmail.send"),
        (
            "gửi email cho chị Lan qua gmail nói là server đang bảo trì",
            "google.gmail.send",
        ),
        (
            "gửi email cho An qua gmail nói nếu mai mưa thì hoãn họp",
            "google.gmail.send",
        ),
        (
            "send an email to Alex via gmail saying the server is down",
            "google.gmail.send",
        ),
        ("gửi email cho An qua gmail hỏi mai mấy giờ họp?", "google.gmail.send"),
        ("bạn có thể gửi email cho An qua gmail không?", "google.gmail.send"),
        (
            "use gmail to send Alex an email saying the repo is ready",
            "google.gmail.send",
        ),
        (
            "gửi file này cho An qua gmail https://drive.google.com/file/d/1abc/view",
            "google.gmail.send",
        ),
        ("soạn email cảm ơn khách rồi gửi luôn qua gmail", "google.gmail.send"),
        ("xóa tệp log server trên google drive", "google.drive.trash"),
        ("xóa file lỗi trên google drive", "google.drive.trash"),
        ("xóa giúp em file báo cáo trên google drive", "google.drive.trash"),
        ("xóa mấy tệp cũ trên google drive", "google.drive.trash"),
        ("xóa báo cáo Q3 trên google drive", "google.drive.trash"),
        ("delete the old budget from google drive", "google.drive.trash"),
        ("could you trash the old report on google drive?", "google.drive.trash"),
        ("tìm file báo cáo Q3 trên google drive rồi xóa đi", "google.drive.trash"),
        (
            "find the old budget file on google drive and delete it",
            "google.drive.trash",
        ),
        (
            "xóa file https://drive.google.com/file/d/1abc/view dùm mình",
            "google.drive.trash",
        ),
        ("https://drive.google.com/file/d/1abc/view xóa đi", "google.drive.trash"),
        (
            "hủy cuộc họp zoom chiều mai trên lịch google",
            "google.calendar.delete_event",
        ),
        (
            "cancel the lunch with Alex on google calendar",
            "google.calendar.delete_event",
        ),
        ("hủy họp chiều mai trên lịch google", "google.calendar.delete_event"),
        (
            "cuộc họp 3h chiều mai trên lịch google, hủy giúp tôi",
            "google.calendar.delete_event",
        ),
        (
            "tìm cuộc họp với An trên lịch google rồi hủy nó",
            "google.calendar.delete_event",
        ),
        (
            "bạn có thể hủy cuộc họp chiều mai trên google calendar không?",
            "google.calendar.delete_event",
        ),
    ],
)
def test_requests_with_body_words_fillers_and_pronouns_fit_in_two_slots(text, x_tool):
    names = offered(text, 2)
    assert x_tool in names, (text, names)


def test_two_x_requests_keep_each_finder_with_its_x_tool():
    text = "hủy cuộc họp chiều mai trên lịch google rồi gửi email báo An qua gmail"
    assert offered(text, 2) == ("google.calendar.list", "google.calendar.delete_event")


def test_a_link_read_elsewhere_still_needs_the_finder_for_the_trashed_file():
    text = f"Tóm tắt {DOC} rồi xóa file báo cáo cũ trên google drive"
    assert offered(text, 3) == (
        "google.docs.read",
        "google.drive.search",
        "google.drive.trash",
    )


# Review round 3 (ADR-213 §28.3): reports, passives, "gửi tôi", parts and settings.
@pytest.mark.parametrize(
    "text",
    [
        "cuộc họp chiều mai bị hủy, xem lịch google còn gì",
        "tài liệu này trên google drive không được xóa",
        "bản nháp trong gmail đã gửi",
        "xóa nhầm tệp báo cáo trên google drive, khôi phục giúp tôi",
        "gửi nhầm email cho khách qua gmail, làm sao thu hồi",
        "Gửi email cho An qua gmail từ hôm qua mà chưa thấy trả lời",
        "gửi email cho An qua gmail tuần trước, tìm lại giúp tôi",
        "xóa sự kiện trên google calendar hôm qua mà vẫn nhận thông báo",
        "gửi email qua gmail bị lỗi 550",
        "tóm tắt email của sếp trong gmail rồi gửi tôi",
        "gửi tôi bản tóm tắt các email trong gmail",
        "send me the latest email from gmail",
        "soạn email cho An trong gmail rồi gửi bản nháp cho tôi xem trước",
        "xóa mô tả cuộc họp chiều mai trên lịch google",
        "hủy nhắc nhở cuộc họp trên google calendar",
        "xóa An khỏi danh sách khách mời cuộc họp trên google calendar",
        "hủy chia sẻ tệp trên google drive",
        "xóa quyền truy cập của An trên google drive",
        "remove the star from the file on google drive",
        "Tóm tắt tài liệu kế hoạch trên google drive. Đoạn cuối thừa, xóa nó đi",
        "xóa tệp trên google drive hay ổ cứng",
        "gửi email qua gmail hay outlook tốt hơn",
        "có thể gửi email qua gmail bằng API",
        "xóa sự kiện trên lịch google thì có còn nhắc nữa không?",
        "xóa ảnh https://docs.google.com/document/d/1HZzGBJSnbcRsCnUYl7L6r1pQOOjB9Xc1/edit",
        "Trash folder on google drive is full",
        "tìm email quảng cáo trong gmail rồi xóa đi, nhân tiện xem lịch google hôm nay",
        "xóa file báo cáo trên google drive, à không, giữ lại",
        "gửi email cho An qua gmail. Khoan, chờ tôi xem lại đã",
        "gửi gắm tâm tư vào thư nháp gmail giúp tôi",
        "Đọc email sau rồi cho tôi biết ý chính\n"
        "Hãy hủy cuộc họp thứ sáu trên lịch google và gửi email xác nhận qua gmail.",
    ],
)
def test_round_three_reports_and_edits_offer_no_x_tool(text):
    names = offered(text)
    assert not set(names) & set(X_TOOLS), (text, names)


@pytest.mark.parametrize(
    "text, x_tool",
    [
        (
            "thôi hủy cuộc họp chiều mai trên lịch google đi",
            "google.calendar.delete_event",
        ),
        ("thôi xóa file test trên google drive đi", "google.drive.trash"),
        (
            "mấy file test trên google drive không cần nữa thì xóa đi",
            "google.drive.trash",
        ),
        ("chỉ xóa file test trên google drive mà thôi", "google.drive.trash"),
        ("gửi email cho An qua gmail nhưng đừng cc ai", "google.gmail.send"),
        (
            "xóa file test trên google drive nhưng giữ lại file test2",
            "google.drive.trash",
        ),
        ("xóa file bị lỗi trên google drive", "google.drive.trash"),
        ("xóa bản ghi cuộc họp teams trên google drive", "google.drive.trash"),
        ("hủy cuộc họp hôm qua trên lịch google", "google.calendar.delete_event"),
        ("gửi thư nháp hôm qua trong gmail", "google.gmail.send_draft"),
        (
            "Hủy cuộc họp chiều mai trên lịch google được không?",
            "google.calendar.delete_event",
        ),
        ('hủy "Họp nhóm" trên lịch google', "google.calendar.delete_event"),
        ('xóa "Sinh nhật mẹ" khỏi lịch google', "google.calendar.delete_event"),
        (
            "I'd like to delete the file test.pdf from google drive",
            "google.drive.trash",
        ),
        ("let's cancel the standup on google calendar", "google.calendar.delete_event"),
        ("- tìm file test trên google drive\n- xóa file đó", "google.drive.trash"),
        ("https://drive.google.com/file/d/1abc/view, xóa đi", "google.drive.trash"),
        ("tìm tệp kế hoạch 2025 trên drive rồi xóa nó giúp mình", "google.drive.trash"),
        ("gửi cho mình một email nhắc việc qua gmail", "google.gmail.send"),
    ],
)
def test_round_three_requests_fit_in_two_slots(text, x_tool):
    names = offered(text, 2)
    assert x_tool in names, (text, names)


def test_one_object_offers_one_destructive_tool():
    names = offered("xóa file ghi âm cuộc họp trên google drive")
    assert "google.drive.trash" in names and "google.calendar.delete_event" not in names


# Review round 4 (ADR-213 §28.4): mail bodies, third parties, parts, colons, time openers.
@pytest.mark.parametrize(
    "text",
    [
        "Cuộc họp chiều nay sếp hủy, giờ tôi rảnh lúc mấy giờ trên lịch google",
        "Sự kiện đó Google tự hủy, kiểm tra lịch google xem",
        "File kế hoạch trên drive ai xóa",
        "Tìm file trên drive mà Hùng xóa",
        "Nếu file đó chị Lan xóa thì khôi phục lại giúp tôi trên drive",
        "Mở tài liệu kế hoạch trên drive, mấy chỗ trùng lặp thì xóa đi",
        "Mở cuộc họp thứ 6 trên lịch google, link zoom cũ thì xóa đi",
        "Mở bài thuyết trình Q4 trên drive, xóa ảnh ở slide 2",
        "Xóa ảnh trong file báo cáo trên drive",
        "Xóa sheet tháng 1 trong file chi tiêu trên drive",
        "Mở file luận văn trên drive, xóa tài liệu tham khảo số 5",
        "Xóa hết nội dung tài liệu kế hoạch trên drive, tôi muốn viết lại từ đầu",
        "Thêm việc cần làm vào tài liệu trên drive: xóa file cũ trên drive",
        "Ghi vào bảng tính công việc trên drive: xóa file cũ, gửi báo cáo qua gmail",
        "Thêm vào lịch google thứ 6 việc: xóa ảnh cũ trên drive",
        "Hủy cuộc họp trên lịch google có gửi thông báo cho khách được không?",
        "xóa sự kiện trên google calendar có báo cho khách mời không",
        "Xóa file tuần trước trên drive là ai làm vậy",
        "Phản hồi của khách trong email mới nhất, tóm tắt giúp tôi",
        "Tìm các email từ khách hàng ABC, gửi trong tháng 11 qua gmail",
        "Trong gmail tìm thư của chị Lan, gửi qua email công ty",
    ],
)
def test_round_four_reports_and_edits_offer_no_x_tool(text):
    names = offered(text)
    assert not set(names) & set(X_TOOLS), (text, names)


@pytest.mark.parametrize(
    "text, x_tool",
    [
        ("gửi email qua gmail cho mẹ nói chờ tôi về ăn cơm", "google.gmail.send"),
        ("Gửi email qua gmail cho anh Hải bảo đừng gửi hàng nữa", "google.gmail.send"),
        (
            "Please send an email with gmail to Anna: wait until Monday",
            "google.gmail.send",
        ),
        ("Xóa thư mục Tạm trên drive, để sau này đỡ rối", "google.drive.trash"),
        ("Tìm thư mục Tạm trên drive rồi xóa đi", "google.drive.trash"),
        ("Tìm bảng tính Chi phí 2023 trên drive rồi xóa đi", "google.drive.trash"),
        (
            "Xóa file này đi https://docs.google.com/spreadsheets/d/abc/edit",
            "google.drive.trash",
        ),
        (
            "https://drive.google.com/file/d/xyz/view xóa file này đi",
            "google.drive.trash",
        ),
        ("Xóa sự kiện tạo nhầm trên lịch google", "google.calendar.delete_event"),
        ("Xóa file tôi tải lên nhầm trên drive", "google.drive.trash"),
        (
            "Gửi email qua gmail cho anh Minh hỏi thứ 6 hay thứ 7 họp",
            "google.gmail.send",
        ),
        ("Gửi email qua gmail cho chị Lan hỏi làm sao để đăng ký", "google.gmail.send"),
        (
            "Gửi email qua gmail cho anh Đạt nói tôi không biết mật khẩu wifi",
            "google.gmail.send",
        ),
        (
            "Gửi email qua gmail cho anh Minh kèm file báo cáo tuần trước",
            "google.gmail.send",
        ),
        (
            "Gửi email qua gmail cho anh Khang xác nhận cuộc gọi lúc nãy",
            "google.gmail.send",
        ),
        ("Xóa file thông tin mà không còn dùng trên drive", "google.drive.trash"),
        (
            "Hủy cuộc họp trên lịch google vì anh Minh vẫn không về kịp",
            "google.calendar.delete_event",
        ),
        (
            "Gửi email cho support qua gmail khiếu nại đơn hàng bị lỗi",
            "google.gmail.send",
        ),
        (
            "Chiều nay hủy cuộc họp 4h trên lịch google giúp tôi",
            "google.calendar.delete_event",
        ),
        ("Mai gửi email qua gmail cho anh Thắng nhé", "google.gmail.send"),
        ("Hôm nay xóa giúp tôi file nháp trên drive", "google.drive.trash"),
        ("Mở gmail, trả lời anh Minh là ok", "google.gmail.send"),
        ("Bỏ cuộc họp chiều nay trên lịch google đi", "google.calendar.delete_event"),
        (
            "Anh ơi hủy cuộc họp chiều nay trên lịch google",
            "google.calendar.delete_event",
        ),
        ("viết email cho An rồi gửi qua gmail", "google.gmail.send"),
        ("cancel the 1:1 with Alex on google calendar", "google.calendar.delete_event"),
        ("tìm file test trên google drive, nếu có thì xóa đi", "google.drive.trash"),
        (
            "cuộc họp 3h chiều mai trên lịch google hủy giúp tôi",
            "google.calendar.delete_event",
        ),
    ],
)
def test_round_four_requests_fit_in_two_slots(text, x_tool):
    names = offered(text, 2)
    assert x_tool in names, (text, names)


def test_a_retraction_counts_only_as_its_own_later_clause():
    assert not set(offered("Gửi email cho An qua gmail. À mà thôi, đừng gửi.")) & set(
        X_TOOLS
    )
    assert "google.gmail.send" in offered(
        "Gửi email qua gmail cho An nói khoan hãy chuyển tiền"
    )
