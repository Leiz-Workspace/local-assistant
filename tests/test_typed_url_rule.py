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
from tests.test_agent_decision_cut import core  # noqa: F401 (pytest fixture)

UNREAD_URL = "[Host: unread URL]"


def narrowed(schema):
    """(url enum, any other choice offered) of an action grammar."""
    enum, free = None, False
    for variant in schema["properties"]["action"]["anyOf"]:
        if "answer" in variant["properties"]:
            free = True
            continue
        calls = variant["properties"]["call"]["anyOf"]
        if len(calls) == 1 and calls[0]["properties"]["tool"] == {"const": "web.fetch"}:
            url = calls[0]["properties"]["args"].get("properties", {}).get("url")
            enum = url["enum"] if url and "enum" in url else None
        else:
            free = True
    return enum, free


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


def fetch_step(text, catalog_items, history, refused=False):
    from src.application.services.agent_loop import latest_owner_urls, next_catalog

    messages = [{"role": "user", "content": text}]
    catalog = next_catalog(
        catalog_items, history, owner_urls=latest_owner_urls(messages)
    )
    content, schema, _ = build_action_request(
        messages, catalog=catalog, action_history=history, refused=refused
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
    assert narrowed(schema) == (["https://b.example/q"], False)


def test_a_creation_turn_reads_the_other_page_before_creating():
    catalog, _, schema = fetch_step(TWO + " rồi tạo file Excel", entries(), READ_A)
    assert "web.fetch" in names(catalog) and len(names(catalog)) > 1
    assert narrowed(schema) == (["https://b.example/q"], False)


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


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "check, forced_url",
    [
        ({"words": "đừng mở", "decision": "skip"}, False),
        ({"words": "", "decision": "read"}, True),
        (("{", "length"), False),
    ],
)
async def test_the_action_step_asks_the_check_before_narrowing(
    request, check, forced_url
):
    """The product asks CORE whether the unread page was refused, then builds the step:
    "read" narrows it to the page; "skip" or a broken check offers no web.fetch."""
    from apps.harness.inference import UNREAD_CHECK_SCHEMA
    from src.application.services.agent_loop import latest_owner_urls, next_catalog

    backend = request.getfixturevalue("core")
    messages = [{"role": "user", "content": f"So sánh {A_URL} và {B_URL}"}]
    reads = [item for item in entries() if item["name"] in READS]
    catalog = next_catalog(reads, READ_A, owner_urls=latest_owner_urls(messages))
    backend["replies"] = [
        check if isinstance(check, tuple) else (check, "stop"),
        ({"action": {"answer": {"text": "A"}}}, "stop"),
    ]
    await backend["inference"].action(messages, catalog=catalog, action_history=READ_A)
    first, second = backend["bodies"]
    assert first["response_format"]["json_schema"]["schema"] == UNREAD_CHECK_SCHEMA
    assert first["messages"][-1]["content"].endswith(
        f"<<<\n{messages[0]['content']}\n>>>"
    )
    schema = second["response_format"]["json_schema"]["schema"]
    if forced_url:
        assert narrowed(schema) == ([B_URL], False)
    else:
        assert "web.fetch" not in offered(schema) and narrowed(schema) == (None, True)


@pytest.mark.asyncio
async def test_no_check_is_asked_on_an_ordinary_step(request):
    backend = request.getfixturevalue("core")
    messages = [{"role": "user", "content": "Tìm giá vàng hôm nay"}]
    reads = [item for item in entries() if item["name"] in READS]
    backend["replies"] = [({"action": {"answer": {"text": "A"}}}, "stop")]
    await backend["inference"].action(messages, catalog=reads, action_history=[])
    assert len(backend["bodies"]) == 1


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
    assert narrowed(schema) == (expected, False)


A_URL, B_URL = "https://a.example/p", "https://b.example/q"
READS = ("web.search", "web.fetch")


def forced(text, history=None):
    """The url enum of the next step when it is narrowed to web.fetch, else None."""
    reads = [item for item in entries() if item["name"] in READS]
    _, body, schema = fetch_step(text, reads, READ_A if history is None else history)
    enum, free = narrowed(schema)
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


def offered(schema):
    """Tool names an action grammar allows."""
    names = set()
    for variant in schema["properties"]["action"]["anyOf"]:
        call = variant["properties"].get("call")
        for option in call.get("anyOf", [call]) if call else ():
            names.add(option["properties"]["tool"]["const"])
    return names


def test_a_refused_page_is_never_offered():
    """Reviews of 82b7732, 546c661 and 484dc79: forcing a refused page reaches a host the
    user refused. Live 2026-12-05 the soft rule alone still let CORE fetch it ("dung mo
    <URL> nhé"). When the unread-link check says "skip", the step offers no web.fetch."""
    from apps.harness.inference import UNREAD_URL_WITHHELD_RULE

    reads = [item for item in entries() if item["name"] in READS]
    _, body, schema = fetch_step(
        f"Đọc {A_URL}, đừng mở {B_URL}", reads, READ_A, refused=True
    )
    # After a fetch the read catalog offers only web.fetch, so the answer alone is left.
    assert offered(schema) == set() and narrowed(schema) == (None, True)
    assert UNREAD_URL_WITHHELD_RULE.format(urls=B_URL) in body


def test_a_refused_page_keeps_the_creation_tools():
    """Review of 484dc79: "read A, make an Excel file, don't open B" lost xlsx."""
    _, body, schema = fetch_step(
        f"Đọc {A_URL} rồi tạo file Excel bảng giá, đừng mở {B_URL}",
        entries(),
        READ_A,
        refused=True,
    )
    assert "sheet.create_xlsx" in offered(schema) and "web.fetch" not in offered(schema)
    assert "does not want" in body


def test_an_unrefused_page_is_the_only_choice():
    reads = [item for item in entries() if item["name"] in READS]
    _, body, schema = fetch_step(
        f"So sánh dân số theo {A_URL} và {B_URL}", reads, READ_A
    )
    assert narrowed(schema) == ([B_URL], False)


def test_the_unread_check_is_asked_only_when_the_step_would_be_narrowed():
    from apps.harness.inference import unread_check_needed
    from src.application.services.agent_loop import latest_owner_urls, next_catalog

    def needed(text, history):
        messages = [{"role": "user", "content": text}]
        reads = [item for item in entries() if item["name"] in READS]
        catalog = next_catalog(reads, history, owner_urls=latest_owner_urls(messages))
        return unread_check_needed(messages, catalog, history)

    two = f"So sánh {A_URL} và {B_URL}"
    assert needed(two, READ_A) is True
    assert needed(two, []) is False
    assert needed(f"Đọc {A_URL}", READ_A) is False
    search = [
        {"tool": "web.search", "state": "completed", "code": None, "args": {"q": "x"}},
        {
            "tool": "web.fetch",
            "state": "completed",
            "code": None,
            "args": {"url": "https://c.example/z"},
        },
    ]
    assert needed(two, search) is False


def test_the_unread_check_quotes_the_message_and_names_the_pages():
    from apps.harness.inference import UNREAD_CHECK_SCHEMA, unread_check_request

    text = f"Đọc **{A_URL}** rồi https://b.example/q/., còn lại thì thôi"
    history = [
        {
            "tool": "web.fetch",
            "state": "completed",
            "code": None,
            "args": {"url": A_URL},
        }
    ]
    (message,) = unread_check_request([{"role": "user", "content": text}], history)
    body = message["content"]
    assert message["role"] == "user" and body.endswith(f"<<<\n{text}\n>>>")
    assert f"Link {A_URL} has been read; https://b.example/q/ has not" in body
    assert list(UNREAD_CHECK_SCHEMA["properties"]) == ["words", "decision"]


@pytest.mark.parametrize(
    "raw, refused",
    [
        ('{"words": "", "decision": "read"}', False),
        ('{"words": "đừng mở", "decision": "skip"}', True),
        ('{"decision": "maybe"}', True),
        ("not json", True),
        (None, True),
        ("[]", True),
    ],
)
def test_only_a_clean_read_decision_forces_the_page(raw, refused):
    """A broken check never forces a page the user may have refused."""
    from apps.harness.inference import unread_decision

    assert unread_decision(raw) is refused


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


@pytest.mark.parametrize(
    "typed, named",
    [
        ("https://b.example/q/.", "https://b.example/q/"),
        ("**https://b.example/q-**", "https://b.example/q-"),
        ("https://b.example/Foo_(y).", "https://b.example/Foo_(y)"),
    ],
)
def test_the_unread_note_names_the_typed_form(typed, named):
    """Review of 484dc79: the note named the page key, which cuts "/" and "-"."""
    from src.application.services.agent_loop import (
        UNREAD_NOTE,
        latest_owner_urls,
        note_unread,
    )

    messages = [{"role": "user", "content": f"So sánh {A_URL} và {typed}"}]
    observations = [observation("page A")]
    note_unread(observations, READ_A, latest_owner_urls(messages))
    assert observations[0].text.endswith(UNREAD_NOTE.format(urls=named))


@pytest.mark.parametrize(
    "text, refused",
    [
        (f"doc {A_URL} roi cho biet dien tich, dung mo {B_URL} nhé", True),
        (f"doc {A_URL}, dung co mo {B_URL}", True),
        (f"Doc {A_URL}, dung dong vao {B_URL}", True),
        (f"doc {A_URL} nha, {B_URL} dung dong vao nhé", True),
        (f"doc {A_URL}, {B_URL} thi dung doc", True),
        (f"doc ky {A_URL} va {B_URL}, dung doc luot", False),
        (f"dung {A_URL} va {B_URL} de so sanh gia", False),
        (f"Đọc {A_URL} và {B_URL} rồi so sánh", False),
    ],
)
def test_the_unaccented_refused_link_verb_needs_no_check(text, refused):
    """The check's commonest miss: unaccented "đừng mở <URL>" ("dung" is also "dùng")."""
    from apps.harness.inference import refused_link_verb

    assert refused_link_verb([{"role": "user", "content": text}]) is refused


@pytest.mark.asyncio
async def test_a_refused_link_verb_skips_without_asking(request):
    from src.application.services.agent_loop import latest_owner_urls, next_catalog

    backend = request.getfixturevalue("core")
    messages = [{"role": "user", "content": f"doc {A_URL}, dung mo {B_URL} nhé"}]
    reads = [item for item in entries() if item["name"] in READS]
    catalog = next_catalog(reads, READ_A, owner_urls=latest_owner_urls(messages))
    backend["replies"] = [({"action": {"answer": {"text": "A"}}}, "stop")]
    await backend["inference"].action(messages, catalog=catalog, action_history=READ_A)
    (body,) = backend["bodies"]
    assert "web.fetch" not in offered(body["response_format"]["json_schema"]["schema"])
