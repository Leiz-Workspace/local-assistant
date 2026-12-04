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
