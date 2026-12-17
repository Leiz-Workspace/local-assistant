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
