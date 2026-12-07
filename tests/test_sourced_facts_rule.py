"""The first step of a creation request asks for sourced facts (owner 2026-12-05).

Live 2026-12-05: a Word file of three Vietnamese history books and an Excel list of their
authors were created straight from the model's memory, with wrong authors. The decision
request of a creation step that offers web.search now says to search for specific facts
first and to mark the unsourced ones; a typed page, a later step or an image does not get it.
"""

from apps.harness.inference import (
    SOURCED_FACTS_RULE,
    build_action_request,
    sourced_facts_step,
)
from src.application.services.agent_loop import next_catalog
from tests.test_agent_create_tools import entries

BOOKS = [
    {
        "role": "user",
        "content": "Tạo một file Word giới thiệu 3 cuốn sách hay về lịch sử Việt Nam",
    }
]


def request_text(messages, catalog, history=()):
    content, _, _ = build_action_request(
        messages, catalog=catalog, action_history=list(history)
    )
    return content[-1]["content"]


def test_the_first_creation_step_with_search_gets_the_rule():
    catalog = next_catalog(entries(), [])
    assert sourced_facts_step(BOOKS, catalog, [])
    assert SOURCED_FACTS_RULE in request_text(BOOKS, catalog)


def test_a_step_after_a_read_does_not_get_it():
    history = [{"tool": "web.search", "state": "completed"}]
    catalog = next_catalog(entries(), history)
    assert not sourced_facts_step(BOOKS, catalog, history)
    assert SOURCED_FACTS_RULE not in request_text(BOOKS, catalog, history)


def test_a_typed_page_keeps_its_own_rule():
    messages = [
        {
            "role": "user",
            "content": "Đọc https://vi.wikipedia.org/wiki/Hà_Nội rồi tạo file Word",
        }
    ]
    catalog = next_catalog(entries(), [])
    assert not sourced_facts_step(messages, catalog, [])


def test_no_search_or_only_an_image_offered_does_not_get_it():
    catalog = next_catalog(entries(), [])
    no_search = [item for item in catalog if item["name"] != "web.search"]
    assert not sourced_facts_step(BOOKS, no_search, [])
    image_only = [
        item for item in catalog if item["name"] in {"web.search", "image.generate"}
    ]
    assert not sourced_facts_step(BOOKS, image_only, [])
    reads_only = [item for item in catalog if item["effect"] == "R"]
    assert not sourced_facts_step(BOOKS, reads_only, [])


def test_the_rule_names_the_unsourced_mark_and_the_no_search_cases():
    assert "cần kiểm tra" in SOURCED_FACTS_RULE
    assert "user's own data" in SOURCED_FACTS_RULE


def test_an_attached_file_is_the_source():
    """Review 2026-12-05: a file built from an attachment is not sent to web.search."""
    catalog = next_catalog(entries(), [])
    assert not sourced_facts_step(BOOKS, catalog, [], attachments=[b"attached text"])
    content, _, _ = build_action_request(
        BOOKS, catalog=catalog, action_history=[], attachments=[b"attached text"]
    )
    assert SOURCED_FACTS_RULE not in content[-1]["content"]


def test_a_url_in_an_earlier_answer_does_not_turn_the_rule_off():
    """Review 2026-12-05: an assistant URL is model-written text, never proof of a source.

    The rule itself says that facts an earlier search or fetch returned may be reused.
    """
    messages = [
        {"role": "user", "content": "Tìm 3 cuốn sách hay về lịch sử Việt Nam"},
        {
            "role": "assistant",
            "content": "Việt Nam sử lược – Trần Trọng Kim https://example.vn/a. "
            "Bạn có muốn tôi tạo file Word không?",
        },
        {"role": "user", "content": "Có, làm đi"},
    ]
    catalog = next_catalog(entries(), [])
    assert sourced_facts_step(messages, catalog, [])
    assert "earlier web.search or web.fetch" in SOURCED_FACTS_RULE


def test_the_rule_reads_a_named_site_instead_of_searching():
    assert "giavang.org" in SOURCED_FACTS_RULE and "web.fetch" in SOURCED_FACTS_RULE
