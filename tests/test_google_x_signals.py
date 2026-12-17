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
