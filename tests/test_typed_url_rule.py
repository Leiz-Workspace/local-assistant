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


def narrowed(schema):
    """(url enum, declined answer offered, free answer offered) of an action grammar."""
    from apps.harness.inference import DECLINED_ANSWER

    enum, declined, free = None, False, False
    for variant in schema["properties"]["action"]["anyOf"]:
        if "answer" in variant["properties"]:
            text = variant["properties"]["answer"]["properties"]["text"]
            if text == {"const": DECLINED_ANSWER}:
                declined = True
            else:
                free = True
            continue
        calls = variant["properties"]["call"]["anyOf"]
        if len(calls) == 1 and calls[0]["properties"]["tool"] == {"const": "web.fetch"}:
            url = calls[0]["properties"]["args"].get("properties", {}).get("url")
            enum = url["enum"] if url and "enum" in url else None
    return enum, declined, free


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
    assert len(variants) == 1
    assert narrowed(schema) == (["https://b.example/q"], False, False)


def test_a_creation_turn_reads_the_other_page_before_creating():
    catalog, _, schema = fetch_step(TWO + " rồi tạo file Excel", entries(), READ_A)
    assert "web.fetch" in names(catalog) and len(names(catalog)) > 1
    assert narrowed(schema) == (["https://b.example/q"], False, False)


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
    assert narrowed(schema) == (expected, False, False)


A_URL, B_URL = "https://a.example/p", "https://b.example/q"
READS = ("web.search", "web.fetch")


def forced(text, history=None):
    """The url enum of the next step when it is narrowed to web.fetch, else None."""
    reads = [item for item in entries() if item["name"] in READS]
    _, body, schema = fetch_step(text, reads, READ_A if history is None else history)
    enum, declined, free = narrowed(schema)
    if free:
        return None, body
    return enum, body


@pytest.mark.parametrize(
    "text",
    [
        f"So sánh dân số theo {A_URL} và {B_URL}",
        f"Compare {A_URL} and {B_URL} and tell me which is cheaper",
        f"Summarize these 2 articles: {A_URL} {B_URL}",
        f"Read these two articles and give me the key points: {A_URL} {B_URL}",
        f"Đọc giúp mình 2 bài này và tóm tắt ý chính: {A_URL} {B_URL}",
        f"Phân tích {A_URL} và {B_URL}",
    ],
)
def test_a_plain_request_with_two_typed_pages_reads_the_second(text):
    """Reviews of 7711b29 and 20a4dc9: plain read requests were missed by word lists."""
    enum, body = forced(text)
    assert enum == [B_URL] and f"{B_URL} is still unread" in body


REFUSALS = [
    f"Đọc {A_URL}, đừng mở {B_URL}",
    f"Read {A_URL}, don\u2019t open {B_URL}",
    f"Read {A_URL}, don\u2018t open {B_URL}",
    f"Read {A_URL}, not {B_URL}",
    f"Use {A_URL} only; {B_URL} is outdated",
    f"Read {A_URL} instead of {B_URL}",
    f"Just read {A_URL}. Avoid {B_URL}, it is a scam site",
    f"Read {A_URL} \u274c {B_URL}",
    f"Đọc {A_URL}, tránh {B_URL} vì có virus",
    f"Doc {A_URL}, khong can doc {B_URL}",
    f"Đọc {A_URL}, ko cần mở {B_URL}",
    f"Đọc {A_URL} và {B_URL}, bỏ qua link số 2",
    f"Đọc {A_URL}, còn {B_URL} thì thôi",
    f"Đọc {A_URL}, bỏ {B_URL} đi",
    f"Đọc {A_URL}, không phải {B_URL}",
    f"Đọc mỗi {A_URL} là đủ, {B_URL} bị chặn",
]


@pytest.mark.parametrize("text", REFUSALS)
def test_a_possible_refusal_lets_the_model_decline_with_the_fixed_declaration(text):
    """Reviews of 82b7732 and 546c661: refusals missed by exact patterns forced the refused
    page. Behind any cue the narrowed step offers the other page or DECLINED_ANSWER."""
    from apps.harness.inference import DECLINED_ANSWER

    reads = [item for item in entries() if item["name"] in READS]
    _, body, schema = fetch_step(text, reads, READ_A)
    assert narrowed(schema) == ([B_URL], True, False)
    assert DECLINED_ANSWER in body and "says not to open that page" in body


def test_without_a_cue_the_declaration_is_not_offered():
    """Live 2026-12-05: offered on every step, CORE declined 4 of 5 wanted pages."""
    from apps.harness.inference import DECLINED_ANSWER

    reads = [item for item in entries() if item["name"] in READS]
    _, body, schema = fetch_step(
        f"So sánh dân số theo {A_URL} và {B_URL}", reads, READ_A
    )
    assert narrowed(schema) == ([B_URL], False, False)
    assert DECLINED_ANSWER not in body


@pytest.mark.parametrize(
    "text",
    [
        f"Bạn đọc giúp mình {A_URL} và {B_URL} được không?",
        f"Doc {A_URL} va {B_URL} roi so sanh dan so",
        f"Đọc hai trang {A_URL} và {B_URL} rồi cho biết dân số mỗi thành phố",
    ],
)
def test_ordinary_requests_carry_no_refusal_cue(text):
    from apps.harness.inference import refusal_cue

    assert refusal_cue([{"role": "user", "content": text}]) is False


def test_the_refusal_cue_stays_linear_on_a_maximal_message():
    import time

    from apps.harness.inference import refusal_cue

    for text in (
        "không " * 50000,
        "khong can " * 30000,
        "x" * 200000,
        "don't " * 40000,
    ):
        started = time.monotonic()
        refusal_cue([{"role": "user", "content": text}])
        assert time.monotonic() - started < 2


def test_a_search_result_fetch_never_forces_the_typed_links():
    """Review of 82b7732: a blog link for a footer was forced after a search-result fetch."""
    history = [
        {"tool": "web.search", "state": "completed", "code": None, "args": {"q": "x"}},
        {
            "tool": "web.fetch",
            "state": "completed",
            "code": None,
            "args": {"url": "https://news.example/gold"},
        },
    ]
    text = (
        "Search today's gold price; put my blog https://me.example/blog in the footer"
    )
    enum, body = forced(text, history)
    assert enum is None and "https://me.example/blog" in body


def test_a_list_of_links_whose_first_link_was_read_reads_the_others_too():
    """The model's own fetch of one typed link is the sign the request needs the pages.

    A link list costs at most MAX_FETCHES owner-typed reads, while a miss let CORE answer
    for an unread page from memory. Live, a link list is created without any fetch.
    """
    links = f"Tạo file Markdown liệt kê các link: {A_URL} {B_URL}"
    assert forced(links)[0] == [B_URL]


@pytest.mark.parametrize(
    "typed, expected",
    [
        ("https://docs.example/3/", "https://docs.example/3/"),
        ("https://docs.example/3/.", "https://docs.example/3/"),
        ("https://a.example/x-", "https://a.example/x-"),
        ("**https://a.example/y**", "https://a.example/y"),
        ("https://x.example/some_user_", "https://x.example/some_user_"),
        ("https://a.example/z_.", "https://a.example/z_"),
        ("https://en.example/wiki/Yahoo%21", "https://en.example/wiki/Yahoo%21"),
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


def observation(text, state="completed"):
    from src.application.services.agent_loop import ToolObservation

    return ToolObservation("1", "web.fetch", state, None, text, False)


def test_a_typed_page_left_unread_is_named_to_the_reply():
    """The reply must never quote a page nobody read, whatever ended the loop."""
    from src.application.services.agent_loop import (
        UNREAD_NOTE,
        latest_owner_urls,
        note_unread,
    )

    messages = [{"role": "user", "content": f"So sánh {A_URL} và {B_URL}"}]
    observations = [observation("page A")]
    note_unread(observations, READ_A, latest_owner_urls(messages))
    assert observations[0].text.endswith(UNREAD_NOTE.format(urls=B_URL))


@pytest.mark.parametrize(
    "text, history",
    [
        (f"So sánh {A_URL} và {B_URL}", "both"),
        (f"Viết thơ về mùa thu, trang của mình là {A_URL}", "none"),
        (f"Đọc {A_URL}", "a"),
    ],
)
def test_no_unread_note_when_every_page_was_read_or_none_was(text, history):
    from src.application.services.agent_loop import latest_owner_urls, note_unread

    steps = {
        "both": READ_A + [{**READ_A[0], "args": {"url": B_URL}}],
        "none": [],
        "a": READ_A,
    }[history]
    observations = [observation("x")]
    note_unread(
        observations, steps, latest_owner_urls([{"role": "user", "content": text}])
    )
    assert observations[0].text == "x"
