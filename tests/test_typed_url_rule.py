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

UNREAD_URL = "[Host: unread URL]"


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


def test_a_list_of_links_whose_first_link_was_read_reads_the_others_too():
    """The model's own fetch of one typed link is the sign the request needs the pages.

    Reviews of 63e80be, 7711b29 and 20a4dc9: every read-intent word list missed plain read
    requests and caught words about the file. Narrowing now follows the model's first
    fetch; a link list costs at most MAX_FETCHES owner-typed reads, while a miss let CORE
    answer for an unread page from memory. Live, a link list is created without a fetch.
    """
    links = (
        "Tạo file Markdown liệt kê các link: https://a.example/p https://b.example/q"
    )
    catalog, body, schema = fetch_step(links, entries(), READ_A)
    assert UNREAD_URL in body and "https://b.example/q is still unread" in body
    (variant,) = schema["properties"]["action"]["anyOf"]
    (call,) = variant["properties"]["call"]["anyOf"]
    assert call["properties"]["args"]["properties"]["url"] == {
        "enum": ["https://b.example/q"]
    }


A_URL, B_URL = "https://a.example/p", "https://b.example/q"


@pytest.mark.parametrize(
    "text",
    [
        f"So sánh giá vàng ở {A_URL} và {B_URL}, nếu không đọc được trang nào thì báo mình",
        f"So sánh {A_URL} và {B_URL}, không mở rộng ra trang khác",
        f"Compare {A_URL} and {B_URL} without opening any other site",
        f"Đọc {A_URL} và {B_URL}, không cần đọc thêm trang khác",
        f"Summarize these 2 articles: {A_URL} {B_URL}",
        f"Read these two articles and give me the key points: {A_URL} {B_URL}",
        f"Đọc giúp mình 2 bài này và tóm tắt ý chính: {A_URL} {B_URL}",
        f"Mình không vào {A_URL} được, bạn đọc giúp rồi so sánh với {B_URL}",
        f"Compare {A_URL} and {B_URL}. If either one is paywalled, don't read it.",
        f"So sánh {A_URL} và {B_URL}; trang nào bắt đăng nhập thì đừng mở nó",
    ],
)
def test_no_wording_keeps_the_other_typed_page_unread(text):
    """Reviews of 7711b29 and 20a4dc9: side clauses and unlisted verbs let CORE skip it."""
    reads = [item for item in entries() if item["name"] in {"web.search", "web.fetch"}]
    _, body, schema = fetch_step(text, reads, READ_A)
    (variant,) = schema["properties"]["action"]["anyOf"]
    (call,) = variant["properties"]["call"]["anyOf"]
    assert call["properties"]["args"]["properties"]["url"] == {"enum": [B_URL]}


@pytest.mark.parametrize(
    "text",
    [
        f"Đọc {A_URL}, đừng mở {B_URL}",
        f"Đừng mở trang {B_URL}, chỉ đọc {A_URL}",
        f"Read {A_URL} and {B_URL} but don't open the second link",
        f"Đọc {A_URL} và {B_URL}, không cần mở link thứ hai",
        f"Don't open the last link: {A_URL} {B_URL}",
    ],
)
def test_a_page_the_user_refuses_by_url_or_position_is_never_offered(text):
    from apps.harness.inference import refused_pages

    assert refused_pages([{"role": "user", "content": text}]) == {B_URL}
    reads = [item for item in entries() if item["name"] in {"web.search", "web.fetch"}]
    _, body, schema = fetch_step(text, reads, READ_A)
    assert UNREAD_URL not in body
    assert any(
        "answer" in v["properties"] for v in schema["properties"]["action"]["anyOf"]
    )


def test_the_refusal_check_stays_linear_on_a_maximal_message():
    import time

    from apps.harness.inference import refused_pages

    for text in (
        "đừng mở " * 40000,
        "đừng mở https://a" + "/a" * 60000,
        "không cần mở link " * 20000,
        "don't open the " * 20000,
    ):
        started = time.monotonic()
        refused_pages([{"role": "user", "content": text}])
        assert time.monotonic() - started < 2


@pytest.mark.parametrize(
    "typed, expected",
    [
        ("https://docs.example/3/", "https://docs.example/3/"),
        ("https://docs.example/3/.", "https://docs.example/3/"),
        ("https://a.example/x-", "https://a.example/x-"),
        ("**https://a.example/y**", "https://a.example/y"),
        ("_https://a.example/z_.", "https://a.example/z"),
        ("“https://a.example/q”", "https://a.example/q"),
        ("https://a.example/q…", "https://a.example/q"),
        ("«https://a.example/r»", "https://a.example/r"),
    ],
)
def test_a_url_keeps_its_own_characters_and_loses_the_sentence_around_it(
    typed, expected
):
    """Reviews of 7711b29 and 20a4dc9: "…/3/" lost its slash, "**…**" and a typed "”"
    (percent-encoded in the fetch target) stayed on the address."""
    from apps.harness.inference import unread_urls

    messages = [{"role": "user", "content": f"Đọc {A_URL} và {typed}"}]
    assert unread_urls(messages, READ_A) == [expected]


def test_a_closing_mark_after_both_pages_leaves_no_page_unread():
    """Review of 20a4dc9: "q%E2%80%9D" counted as a third unread page after both reads."""
    from apps.harness.inference import unread_url_offered

    reads = [item for item in entries() if item["name"] in {"web.search", "web.fetch"}]
    both = READ_A + [{**READ_A[0], "args": {"url": B_URL}}]
    for text in (
        f"So sánh dân số ở “{A_URL}” và “{B_URL}”",
        f"So sánh {A_URL} và {B_URL}… rồi tóm tắt",
    ):
        messages = [{"role": "user", "content": text}]
        assert not unread_url_offered(messages, reads, both)
