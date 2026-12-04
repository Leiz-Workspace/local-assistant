"""A creation turn whose message types a URL is told to fetch that page first (ADR-203 §19).

Live on 2026-12-05 "Make an Excel sheet ... from <URL>" called web.search first 4/4 in English
although CREATE_ACTION_POLICY already says to fetch a given URL. The first step of such a turn
now carries TYPED_URL_RULE; turns without a typed URL keep the measured request unchanged.
"""

import pytest

from apps.harness.inference import (
    ACTION_POLICY,
    CREATE_ACTION_POLICY,
    TYPED_URL_ANSWER_RULE,
    TYPED_URL_RULE,
    build_action_request,
)
from tests.test_agent_create_tools import entries, names


def request(text, catalog, history=()):
    content, _, _ = build_action_request(
        [{"role": "user", "content": text}],
        catalog=catalog,
        action_history=list(history),
    )
    return content[-1]["content"]


ENGLISH = (
    "Make an Excel sheet of the five tallest buildings from https://example.org/tallest"
)
VIETNAMESE = "Làm bảng Excel 5 tòa nhà cao nhất từ trang https://example.org/tallest"


@pytest.mark.parametrize("text", [ENGLISH, VIETNAMESE])
def test_the_first_creation_step_with_a_typed_url_gets_the_rule(text):
    body = request(text, entries())
    assert CREATE_ACTION_POLICY in body
    assert TYPED_URL_RULE in body
    # The rule sits after the policy and before the tool list.
    assert body.index(CREATE_ACTION_POLICY) < body.index(TYPED_URL_RULE)
    assert body.index(TYPED_URL_RULE) < body.index("[Host: available tools]")


def test_no_rule_without_a_typed_url_or_for_a_file_name():
    assert TYPED_URL_RULE not in request(
        "Make an Excel sheet of 5 tall towers", entries()
    )
    # A file name is not a page to read.
    assert TYPED_URL_RULE not in request("Tạo file giavang.xlsx về giá vàng", entries())


def test_no_rule_without_creation_tools_or_without_web_fetch():
    reads = [item for item in entries() if item["name"] in {"web.search", "web.fetch"}]
    body = request(ENGLISH, reads)
    assert ACTION_POLICY in body and TYPED_URL_RULE not in body
    # A turn without creation tools gets the answer-turn wording instead.
    assert TYPED_URL_ANSWER_RULE in body
    no_fetch = [item for item in entries() if item["name"] != "web.fetch"]
    assert "web.fetch" not in names(no_fetch)
    assert TYPED_URL_RULE not in request(ENGLISH, no_fetch)


def test_no_rule_once_a_step_ran_or_the_page_was_read():
    searched = [{"tool": "web.search", "state": "completed", "code": None}]
    assert TYPED_URL_RULE not in request(ENGLISH, entries(), searched)
    fetched = [
        {
            "tool": "web.fetch",
            "state": "failed",
            "code": "fetch_failed",
            "args": {"url": "https://example.org/tallest"},
        }
    ]
    assert TYPED_URL_RULE not in request(ENGLISH, entries(), fetched)


def test_a_rejected_first_step_keeps_the_rule():
    rejected = [{"tool": "web.search", "state": "rejected", "code": "repeated_action"}]
    assert TYPED_URL_RULE in request(ENGLISH, entries(), rejected)


def test_an_answer_turn_with_a_typed_url_is_told_not_to_quote_unread_pages():
    """Live 2026-12-05: "Đọc trang Https://..." called no tool and still quoted the page."""
    reads = [item for item in entries() if item["name"] in {"web.search", "web.fetch"}]
    body = request("Đọc trang Https://example.org/hanoi và cho biết diện tích", reads)
    assert TYPED_URL_ANSWER_RULE in body and TYPED_URL_RULE not in body
    assert body.index(ACTION_POLICY) < body.index(TYPED_URL_ANSWER_RULE)
    # No typed URL, a step already run, or no web.fetch: no rule.
    assert TYPED_URL_ANSWER_RULE not in request("Diện tích Hà Nội là bao nhiêu?", reads)
    searched = [{"tool": "web.search", "state": "completed", "code": None}]
    assert TYPED_URL_ANSWER_RULE not in request(
        "Đọc trang https://example.org/hanoi", reads, searched
    )
    no_fetch = [item for item in reads if item["name"] != "web.fetch"]
    assert TYPED_URL_ANSWER_RULE not in request(
        "Đọc trang https://example.org/hanoi", no_fetch
    )


def fetch_step(text, catalog_items, history):
    from src.application.services.agent_loop import latest_owner_urls, next_catalog

    messages = [{"role": "user", "content": text}]
    catalog = next_catalog(
        catalog_items, history, owner_urls=latest_owner_urls(messages)
    )
    content, schema, _ = build_action_request(
        messages, catalog=catalog, action_history=history
    )
    return catalog, content[-1]["content"], schema


TWO = "Đọc hai trang https://a.example/p và https://b.example/q rồi so sánh dân số"
READ_A = [
    {
        "tool": "web.fetch",
        "state": "completed",
        "code": None,
        "args": {"url": "https://a.example/p"},
    }
]


def test_the_step_after_one_of_two_typed_pages_can_only_fetch_the_other():
    """Live 2026-12-05: the step with the unread-URL rule answered from memory instead."""
    reads = [item for item in entries() if item["name"] in {"web.search", "web.fetch"}]
    catalog, body, schema = fetch_step(TWO, reads, READ_A)
    assert names(catalog) == ["web.fetch"]
    assert (
        "[Host: unread URL]" in body and "https://b.example/q is still unread" in body
    )
    variants = schema["properties"]["action"]["anyOf"]
    assert len(variants) == 1 and "call" in variants[0]["properties"]
    (call,) = variants[0]["properties"]["call"]["anyOf"]
    assert call["properties"]["tool"] == {"const": "web.fetch"}
    assert call["properties"]["args"]["properties"]["url"] == {
        "enum": ["https://b.example/q"]
    }


def test_a_creation_turn_reads_the_other_page_before_creating():
    catalog, _, schema = fetch_step(TWO + " rồi tạo file Excel", entries(), READ_A)
    assert "web.fetch" in names(catalog) and len(names(catalog)) > 1
    (variant,) = schema["properties"]["action"]["anyOf"]
    (call,) = variant["properties"]["call"]["anyOf"]
    assert call["properties"]["tool"] == {"const": "web.fetch"}


def test_the_grammar_is_free_again_once_every_typed_page_was_tried():
    reads = [item for item in entries() if item["name"] in {"web.search", "web.fetch"}]
    both = [
        *READ_A,
        {
            "tool": "web.fetch",
            "state": "failed",
            "code": "fetch_failed",
            "args": {"url": "https://b.example/q"},
        },
    ]
    _, body, schema = fetch_step(TWO, reads, both)
    assert "[Host: unread URL]" not in body
    assert any(
        "answer" in v["properties"] for v in schema["properties"]["action"]["anyOf"]
    )
    # One typed URL read: no narrowing either.
    _, _, schema = fetch_step("Đọc https://a.example/p", reads, READ_A)
    assert any(
        "answer" in v["properties"] for v in schema["properties"]["action"]["anyOf"]
    )


def test_a_list_of_links_keeps_the_free_grammar_and_a_soft_rule():
    """Review of 63e80be: links that are the content were fetched before the file."""
    links = (
        "Tạo file Markdown liệt kê các link: https://a.example/p https://b.example/q"
    )
    catalog, body, schema = fetch_step(links, entries(), READ_A)
    assert "file.create_md" in names(catalog)
    assert "[Host: unread URL]" in body and "If the request needs" in body
    variants = schema["properties"]["action"]["anyOf"]
    assert any("answer" in variant["properties"] for variant in variants)
    calls = [
        call["properties"]["tool"]["const"]
        for variant in variants
        if "call" in variant["properties"]
        for call in variant["properties"]["call"]["anyOf"]
    ]
    assert "file.create_md" in calls and "web.fetch" in calls


def test_a_page_the_user_says_not_to_open_is_never_forced():
    text = "Đọc https://a.example/p, đừng mở https://b.example/q"
    reads = [item for item in entries() if item["name"] in {"web.search", "web.fetch"}]
    _, body, schema = fetch_step(text, reads, READ_A)
    assert any(
        "answer" in v["properties"] for v in schema["properties"]["action"]["anyOf"]
    )


@pytest.mark.parametrize(
    "typed, expected",
    [
        (
            "https://en.example/wiki/Mercury_(planet)",
            ["https://en.example/wiki/Mercury_(planet)"],
        ),
        ("https://b.example/Foo_(y).", ["https://b.example/Foo_(y)"]),
        (
            "https://b.example/Foo_(y)). và https://c.example/z",
            ["https://b.example/Foo_(y)", "https://c.example/z"],
        ),
        ("(https://d.example/page), rồi so sánh", ["https://d.example/page"]),
    ],
)
def test_each_unread_page_is_offered_once_in_its_typed_form(typed, expected):
    """Review of 63e80be: every cut form was listed, the broken one first."""
    from apps.harness.inference import unread_urls

    messages = [{"role": "user", "content": "Đọc https://a.example/p và " + typed}]
    assert unread_urls(messages, READ_A) == expected
    reads = [item for item in entries() if item["name"] in {"web.search", "web.fetch"}]
    _, body, schema = fetch_step("Đọc https://a.example/p và " + typed, reads, READ_A)
    (variant,) = schema["properties"]["action"]["anyOf"]
    (call,) = variant["properties"]["call"]["anyOf"]
    assert call["properties"]["args"]["properties"]["url"] == {"enum": expected}


def test_the_read_intent_check_stays_linear_on_a_maximal_message():
    import time

    from apps.harness.inference import pages_requested

    for text in (
        "what do " * 32768,
        "đừng " * 52428,
        "theo các " * 29127,
        "đọc " + "giúp " * 40000,
        "không mở cái " * 20000,
    ):
        started = time.monotonic()
        pages_requested([{"role": "user", "content": text}])
        assert time.monotonic() - started < 2


@pytest.mark.parametrize(
    "text, asked",
    [
        (
            "Make an Excel sheet of populations from https://a.example and https://b.example",
            True,
        ),
        ("Tạo bảng Excel từ https://a.example và https://b.example", True),
        ("So sánh diện tích theo https://a.example và https://b.example", True),
        ("Make a CSV of these links: https://a.example https://b.example", False),
        (
            "Lưu giúp mình hai link https://a.example và https://b.example vào file md",
            False,
        ),
        ("Đọc https://a.example, đừng mở https://b.example", False),
    ],
)
def test_the_read_intent_of_a_message_with_several_urls(text, asked):
    from apps.harness.inference import pages_requested

    assert pages_requested([{"role": "user", "content": text}]) is asked


A_URL, B_URL = "https://a.example/p", "https://b.example/q"


@pytest.mark.parametrize(
    "text",
    [
        f"So sánh giá vàng ở {A_URL} và {B_URL}, nếu không đọc được trang nào thì báo mình",
        f"So sánh {A_URL} và {B_URL}, không mở rộng ra trang khác",
        f"Compare {A_URL} and {B_URL} without opening any other site",
        f"Đọc {A_URL} và {B_URL}, không cần đọc thêm trang khác",
        f"Check {A_URL} and {B_URL} and tell me which is cheaper",
        f"Phân tích {A_URL} và {B_URL}",
        f"Đọc giúp mình {A_URL} và {B_URL}",
        f"Open both pages {A_URL} {B_URL} and list the prices",
    ],
)
def test_a_side_clause_never_hides_a_request_to_read_the_pages(text):
    """Review of 7711b29: "không mở rộng", "nếu không đọc được" vetoed the read intent."""
    from apps.harness.inference import pages_requested

    assert pages_requested([{"role": "user", "content": text}]) is True


@pytest.mark.parametrize(
    "text",
    [
        f"Tạo file Markdown tổng hợp các link: {A_URL} {B_URL}",
        f"Make a CSV summary of these links: {A_URL} {B_URL}",
        f"Lưu các link {A_URL} {B_URL} vào file Excel để mình mở sau",
        f"Save {A_URL} and {B_URL} to a file I can open later",
        f"Read {A_URL} but don't open the second link",
        f"Đọc {A_URL}, không cần mở link thứ hai",
    ],
)
def test_words_about_the_file_or_a_refused_page_never_force_a_fetch(text):
    """Review of 7711b29: bare "mở", "summary" and "tổng hợp" read as a request to read."""
    from apps.harness.inference import pages_requested

    assert pages_requested([{"role": "user", "content": text}]) is False


@pytest.mark.parametrize(
    "typed, expected",
    [
        ("https://docs.example/3/", "https://docs.example/3/"),
        ("https://docs.example/3/.", "https://docs.example/3/"),
        ("https://a.example/x-", "https://a.example/x-"),
        ("https://a.example/y_.", "https://a.example/y_"),
        ("https://a.example/z*", "https://a.example/z*"),
    ],
)
def test_a_slash_or_word_character_ending_a_url_stays_in_its_typed_form(
    typed, expected
):
    """Review of 7711b29: "…/3/" was offered as "…/3", an address never typed."""
    from apps.harness.inference import unread_urls

    messages = [{"role": "user", "content": f"Đọc {A_URL} và {typed}"}]
    assert unread_urls(messages, READ_A) == [expected]
