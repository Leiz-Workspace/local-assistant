"""Audit round 13, fetch group: findings 9, 10 and 11.

9: a fetched page larger than about 8 KB lost its middle in the agent loop, so the section
   the user asked about ("...wiki/Hà_Nội#Dân_số", "cho biết dân số") never reached the answer.
10: a URL typed with a capitalised scheme ("Https://..." from a phone keyboard) was refused
    as untrusted by provenance and as invalid by tool_fetch.
11: a markdown link labelled with its own URL ("[url](url)") made the user's URL untrusted.
"""

from types import SimpleNamespace
from uuid import uuid4

import pytest
from test_chat_tools import FakeFetcher, PrivateClient, page, run, tools_for

from apps.harness import chat_tools
from src.application.services.agent_loop import (
    COMPACT_EVIDENCE_BYTES,
    OBSERVATION_BYTES,
    AgentLoop,
    compact_tool_result,
)
from src.application.services.fetch_provenance import (
    FETCH_FOCUS,
    PAGE_END,
    PAGE_GAP,
    fetch_target,
    fetch_url_trusted,
    fragment_phrase,
    https_request,
    owner_targets,
    page_excerpt,
    page_focus,
    request_terms,
)
from src.application.services.tool_registry import ToolRegistry
from src.application.services.web_fetch_policy import WebFetchError, public_url
from src.infrastructure.web_fetch import BoundedWebFetcher
from tests.test_agent_create_tools import answer, call

WIKI = "https://vi.wikipedia.org/wiki/H%C3%A0_N%E1%BB%99i"
SECTIONS = [
    ("tongquan", "Tổng quan"),
    ("tunguyen", "Từ nguyên"),
    ("lichsu", "Lịch sử"),
    ("dialy", "Địa lý"),
    ("khihau", "Khí hậu"),
    ("hanhchinh", "Hành chính"),
    ("danso", "Dân số"),
    ("kinhte", "Kinh tế"),
    ("vanhoa", "Văn hóa"),
    ("giaoduc", "Giáo dục"),
    ("giaothong", "Giao thông"),
    ("thamkhao", "Tham khảo"),
]
FACTS = {
    "danso": "Theo điều tra năm 2023, dân số Hà Nội là 8.587.100 người.",
    "khihau": "Khí hậu Hà Nội là nhiệt đới gió mùa với mùa đông lạnh và khô.",
}


def wiki_text(sentences):
    """A page as static extraction returns it: one line, an infobox naming "Dân số" early."""
    words = ["Hà Nội Thủ đô Việt Nam. Dân số (2023) 8.587.100. Diện tích 3.359 km²."]
    for slug, title in SECTIONS:
        words.append(f"{title} [sửa | sửa mã nguồn]")
        for index in range(sentences):
            words.append(
                f"[{slug}-{index}] Hà Nội là thủ đô của nước Việt Nam, đây là câu {index} "
                "của mục này, có nhiều dữ kiện quan trọng về thành phố."
            )
            if index == 3 and slug in FACTS:
                words.append(FACTS[slug])
    return " ".join(words)


def fetch_evidence(text):
    """The decoded evidence tool_fetch returns for a page, as the agent loop receives it."""
    lines = [
        "Trang web host tải qua /fetch (chỉ HTTPS công khai). " + chat_tools.UNTRUSTED,
        f"URL yêu cầu: {WIKI}",
        f"URL cuối: {WIKI}",
        "Tiêu đề: Hà Nội – Wikipedia tiếng Việt",
        "",
        text,
    ]
    return chat_tools.frame_evidence("fetch", "\n".join(lines))[0]


def kept(text, slug):
    """Indices of a section's sentences present in an observation."""
    return [index for index in range(200) if f"[{slug}-{index}]" in text]


def user(text):
    return [{"role": "user", "content": text}]


# --- finding 10: capitalised scheme --------------------------------------------------------


@pytest.mark.parametrize(
    ("argument", "target"),
    [
        ("Https://vnexpress.net/abc-123.html", "https://vnexpress.net/abc-123.html"),
        ("HTTPS://VNEXPRESS.NET/abc", "https://vnexpress.net/abc"),
        ("hTTp://example.org/old", "https://example.org/old"),
        ("HTTP://example.org/old", "https://example.org/old"),
        (" <Https://example.org/a> ", "https://example.org/a"),
    ],
)
def test_a_capitalised_scheme_names_the_same_request(argument, target):
    """Finding 10: 'Https://' and 'HTTPS://HOST/path' gave no target at all."""
    assert fetch_target(argument) == target


@pytest.mark.parametrize(
    "argument",
    ["Ftp://example.org/a", "FILE:///etc/passwd", "Javascript://x", "HTTPS:/x", "  "],
)
def test_other_schemes_stay_refused_whatever_their_case(argument):
    """Boundary of finding 10: only http and https are matched without case."""
    assert fetch_target(argument) is None


def test_https_request_reports_the_upgrade_only_for_http():
    """tool_fetch reports upgraded_to_https from the same helper provenance uses."""
    assert https_request("HtTp://a.example/x") == ("https://a.example/x", True)
    assert https_request("HTTPS://a.example/x") == ("https://a.example/x", False)
    assert https_request("a.example/x") == ("https://a.example/x", False)
    assert https_request(" <> ") is None


def test_an_auto_capitalised_typed_url_is_trusted_as_typed_or_normalised():
    """Finding 10 live form: 'Https://vnexpress.net/abc-123.html tóm tắt giúp mình'."""
    targets = owner_targets("Https://vnexpress.net/abc-123.html tóm tắt giúp mình")
    assert targets == {"https://vnexpress.net/abc-123.html"}
    for url in (
        "https://vnexpress.net/abc-123.html",
        "Https://vnexpress.net/abc-123.html",
        "HTTPS://vnexpress.net/abc-123.html",
    ):
        assert fetch_url_trusted(url, targets)


@pytest.mark.parametrize(
    "url",
    [
        "https://vnexpress.net/abc-123.html?x=1",
        "https://vnexpress.net/abc-123.html/",
        "https://vnexpress.net/ABC-123.html",
        "http://vnexpress.net/abc-123.html.",
    ],
)
def test_case_folding_never_reaches_past_the_scheme(url):
    """Boundary of finding 10: the path stays compared byte for byte."""
    targets = owner_targets("HTTPS://VNEXPRESS.NET/abc-123.html tóm tắt")
    assert not fetch_url_trusted(url, targets)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("argument", "upgraded"),
    [
        ("Https://example.org/a", False),
        ("HTTPS://EXAMPLE.ORG/a", False),
        ("hTTp://example.org/a", True),
        ("Example.org/a", False),
    ],
)
async def test_tool_fetch_sends_exactly_what_provenance_compares(argument, upgraded):
    """Finding 10: tool_fetch raised web_fetch_url_invalid for 'Https://'; both sides agree now."""
    fetcher = FakeFetcher(page())
    outcome = await run(tools_for(fetcher=fetcher), "fetch", argument)
    assert outcome.state == "done"
    assert outcome.result["upgraded_to_https"] is upgraded
    # BoundedWebFetcher requests public_url(...).url of what it is given.
    assert public_url(fetcher.urls[0]).url == fetch_target(argument)


@pytest.mark.asyncio
@pytest.mark.parametrize("argument", ["FTP://example.org/a", "File://example.org/a"])
async def test_tool_fetch_still_refuses_other_schemes(argument):
    """Boundary of finding 10: the strict policy refuses before any connection."""
    client = PrivateClient("93.184.216.34")
    outcome = await run(
        tools_for(fetcher=BoundedWebFetcher(client=client)), "fetch", argument
    )
    assert outcome.code == "web_fetch_url_invalid" and client.calls == 0


# --- finding 11: markdown links ------------------------------------------------------------


@pytest.mark.parametrize(
    ("owner", "url"),
    [
        (
            "Tóm tắt giúp [https://vnexpress.net/abc-123.html](https://vnexpress.net/abc-123.html)",
            "https://vnexpress.net/abc-123.html",
        ),
        (
            "Đọc [vnexpress.net/abc-123.html](vnexpress.net/abc-123.html) nhé",
            "https://vnexpress.net/abc-123.html",
        ),
        (
            "[Python](https://en.wikipedia.org/wiki/Python_(programming_language))",
            "https://en.wikipedia.org/wiki/Python_(programming_language)",
        ),
        (
            "[https://en.wikipedia.org/wiki/Python_(programming_language)]"
            "(https://en.wikipedia.org/wiki/Python_(programming_language))",
            "https://en.wikipedia.org/wiki/Python_(programming_language)",
        ),
        (
            "Xem https://en.wikipedia.org/wiki/Python_(programming_language) nhé",
            "https://en.wikipedia.org/wiki/Python_(programming_language)",
        ),
        (
            "[bài này](https://vnexpress.net/abc-123.html)",
            "https://vnexpress.net/abc-123.html",
        ),
    ],
)
def test_a_markdown_link_keeps_its_url_trusted(owner, url):
    """Finding 11: '[url](url)' became one token that matched no request."""
    assert fetch_url_trusted(url, owner_targets(owner))


def test_the_joined_markdown_forms_never_become_targets():
    """Finding 11: the '](...' junk token must not be a request of its own."""
    owner = "Tóm tắt [https://vnexpress.net/abc-123.html](https://vnexpress.net/abc-123.html)"
    targets = owner_targets(owner)
    assert not any("](" in target or "%5D(" in target for target in targets)
    for junk in (
        "https://vnexpress.net/abc-123.html](https://vnexpress.net/abc-123.html)",
        "https://vnexpress.net/abc-123.html](https://vnexpress.net/abc-123.html",
        "https://vnexpress.net/abc-123.html]",
        "https://vnexpress.net/abc-123.html/x",
    ):
        assert not fetch_url_trusted(junk, targets)


def test_a_markdown_link_to_another_host_trusts_only_the_typed_hosts():
    """Boundary of finding 11: splitting the link adds no address the owner did not type."""
    targets = owner_targets("[https://a.example/x](https://b.example/y)")
    assert targets >= {"https://a.example/x", "https://b.example/y"}
    assert all(
        target.startswith(("https://a.example/x", "https://b.example/y"))
        for target in targets
    )


# --- finding 9: page budget ----------------------------------------------------------------


def test_fragment_and_request_terms_are_derived_from_the_owner_text():
    """Finding 9: the #fragment fetch_address drops still names the section to keep."""
    assert fragment_phrase(WIKI + "#D%C3%A2n_s%E1%BB%91") == "dân số"
    assert fragment_phrase("https://vi.wikipedia.org/wiki/Hà_Nội#Dân_số") == "dân số"
    assert fragment_phrase("https://example.org/a#") is None
    assert fragment_phrase("https://example.org/a#--") is None
    terms = request_terms(
        "Đọc https://vi.wikipedia.org/wiki/Hà_Nội#Dân_số và cho biết dân số Hà Nội theo trang này"
    )
    assert "dân số" in terms and "trang này" not in terms
    assert not any("wikipedia" in term for term in terms)
    phrases, _ = page_focus(
        WIKI, user("Đọc https://vi.wikipedia.org/wiki/Hà_Nội#Dân_số giúp mình")
    )
    assert phrases == ("dân số",)
    # A fragment typed for another page says nothing about this one.
    phrases, _ = page_focus(WIKI, user("Đọc https://example.org/x#Dân_số"))
    assert phrases == ()


def test_a_page_within_the_budget_is_kept_whole():
    """Finding 9 boundary: a 15.6 KB page lost five sections at the 8 KB cap."""
    evidence = fetch_evidence(wiki_text(6)).decode()
    assert 8192 < len(evidence.encode()) < OBSERVATION_BYTES - 64
    text, cut = compact_tool_result(evidence, OBSERVATION_BYTES, page=((), ()))
    assert cut is False and evidence in text
    for slug, _ in SECTIONS:
        assert kept(text, slug) == list(range(6))


def test_the_fragment_section_beyond_the_head_reaches_the_observation():
    """Finding 9 live case: '...wiki/Hà_Nội#Dân_số' kept only Tổng quan and part of Địa lý."""
    evidence = fetch_evidence(wiki_text(25)).decode()
    assert len(evidence.encode()) > OBSERVATION_BYTES
    focus = page_focus(
        WIKI,
        user(
            "Đọc https://vi.wikipedia.org/wiki/Hà_Nội#Dân_số và cho biết dân số Hà Nội "
            "theo trang này"
        ),
    )
    text, cut = compact_tool_result(evidence, OBSERVATION_BYTES, page=focus)
    assert cut is True and len(text.encode()) <= OBSERVATION_BYTES
    assert text.startswith("[UNTRUSTED TOOL RESULT]\n")
    assert text.endswith("[/UNTRUSTED TOOL RESULT]")
    assert "Tiêu đề: Hà Nội" in text and f"URL cuối: {WIKI}" in text
    assert PAGE_GAP in text and FACTS["danso"] in text
    assert kept(text, "danso")[:4] == [0, 1, 2, 3]
    # Head-heavy, never the tail, and no marker asking for a read that does not exist.
    assert kept(text, "tongquan") and not kept(text, "thamkhao")
    assert "narrower read" not in text


def test_the_request_words_choose_the_section_without_a_fragment():
    """Finding 9: 'cho biết khí hậu' on a long page answered from the lead only."""
    evidence = fetch_evidence(wiki_text(25)).decode()
    focus = page_focus(
        WIKI, user("Đọc https://vi.wikipedia.org/wiki/Hà_Nội và cho biết khí hậu ở đó")
    )
    text, cut = compact_tool_result(evidence, OBSERVATION_BYTES, page=focus)
    assert cut and len(text.encode()) <= OBSERVATION_BYTES
    assert FACTS["khihau"] in text and kept(text, "tongquan")


def test_without_a_focus_the_page_keeps_its_head_and_a_true_marker():
    """Finding 9: a generic request keeps the head only, not half the budget on footers."""
    evidence = fetch_evidence(wiki_text(25)).decode()
    focus = page_focus(WIKI, user("Tóm tắt https://vi.wikipedia.org/wiki/Hà_Nội giúp"))
    text, cut = compact_tool_result(evidence, OBSERVATION_BYTES, page=focus)
    assert cut and PAGE_GAP not in text and PAGE_END in text
    assert len(text.encode()) > OBSERVATION_BYTES - 128
    assert kept(text, "tongquan") == list(range(25))
    assert not kept(text, "thamkhao")


def test_a_match_already_in_the_head_does_not_split_the_page():
    """Finding 9 boundary: the head shows the section, so nothing is moved."""
    evidence = fetch_evidence(wiki_text(25)).decode()
    text, cut = compact_tool_result(
        evidence, OBSERVATION_BYTES, page=(("từ nguyên",), ())
    )
    assert cut and PAGE_GAP not in text and kept(text, "tunguyen") == list(range(25))


def test_a_word_spread_over_the_whole_page_points_nowhere():
    """Finding 9 boundary: a word on every line must not move the cut."""
    evidence = fetch_evidence(wiki_text(25)).decode()
    text, cut = compact_tool_result(
        evidence, OBSERVATION_BYTES, page=((), ("thành phố", "quan trọng"))
    )
    assert cut and PAGE_GAP not in text


@pytest.mark.parametrize("limit", [256, 300, 1024, 4096, 16384, 32768])
def test_the_page_cut_never_exceeds_its_limit(limit):
    """Finding 9 boundary: every layout stays inside the byte budget."""
    text = wiki_text(40)
    for focus in (((), ()), (("dân số",), ()), ((), ("khí hậu",))):
        body, cut = page_excerpt(text, limit, *focus)
        assert cut and len(body.encode()) <= limit
        framed, _ = compact_tool_result(text, max(limit, 256), page=focus)
        assert len(framed.encode()) <= max(limit, 256)


@pytest.mark.parametrize("limit", [256, 4096, 16384])
def test_a_page_cut_twice_keeps_one_end_marker(limit):
    """Review of finding 9: tool_fetch's slot cut and the loop's cut showed PAGE_END twice."""
    once, cut = page_excerpt(wiki_text(60), 32000, ("dân số",))
    assert cut and once.endswith(PAGE_END)
    twice, cut = page_excerpt(once, limit, ("dân số",))
    assert cut and twice.count(PAGE_END) == 1 and len(twice.encode()) <= limit
    # A page that already fits is left exactly as it is.
    assert page_excerpt(once, 32000, ("dân số",)) == (once, False)


def test_other_tool_results_keep_the_8_kb_head_and_tail():
    """Finding 9 scope: only web.fetch pages change; other results compact as before."""
    content = "".join(f"line {n:04d} " + "x" * 80 + "\n" for n in range(400))
    text, cut = compact_tool_result(content)
    assert cut and len(text.encode()) <= COMPACT_EVIDENCE_BYTES
    assert "continue with a narrower read" in text
    assert "line 0000" in text and "line 0399" in text


class PageTools:
    """Chat tools double: a long page for fetch and a long result for search."""

    def __init__(self, evidence, *, fail_fetch=False):
        self.evidence, self.fail_fetch, self.calls = evidence, fail_fetch, []

    async def run(self, owner, call, run_id):
        self.calls.append((call.name, call.argument))
        if call.name == "fetch" and self.fail_fetch:
            return SimpleNamespace(failed=True, code="web_fetch_timeout", evidence=b"")
        if call.name == "search":
            return SimpleNamespace(
                failed=False,
                code=None,
                evidence=("kết quả " * 4000).encode(),
                result={"sources": [{"id": "S1", "url": WIKI}]},
            )
        return SimpleNamespace(failed=False, code=None, evidence=self.evidence)


class Scripted:
    """Scripted agent steps; ``seen`` keeps the tool results each step read."""

    def __init__(self, actions):
        self.actions, self.seen = list(actions), []

    async def agent_call(self, messages, **_):
        self.seen.append(
            [item["content"] for item in messages if item["role"] == "tool"]
        )
        return self.actions.pop(0)


ANSWER = answer("ok")


@pytest.mark.asyncio
async def test_the_agent_loop_observation_carries_the_requested_section():
    """Finding 9 live case end to end: the decision step and the answer read the section."""
    tools = PageTools(fetch_evidence(wiki_text(25)))
    inference = Scripted([call("web.fetch", {"url": WIKI}), ANSWER])
    loop = AgentLoop(inference, ToolRegistry(tools, uuid4()))
    result = await loop.run(
        user(
            "Đọc https://vi.wikipedia.org/wiki/Hà_Nội#Dân_số và cho biết dân số Hà Nội "
            "theo trang này"
        )
    )
    assert tools.calls == [("fetch", WIKI)]
    (observation,) = result.observations
    assert observation.state == "completed" and observation.truncated is True
    assert len(observation.text.encode()) <= OBSERVATION_BYTES
    assert FACTS["danso"] in observation.text
    # The step after the fetch saw the same bounded text the answer reads.
    assert inference.seen[1] == [f"<tool_result>\n{observation.text}\n</tool_result>"]


@pytest.mark.asyncio
async def test_search_results_and_failed_fetches_keep_their_old_bounds():
    """Finding 9 scope: web.search stays at 8 KB and a failed fetch stays 'Tool failed.'."""
    tools = PageTools(b"", fail_fetch=True)
    inference = Scripted(
        [
            call("web.search", {"query": "dân số Hà Nội"}),
            call("web.fetch", {"url": WIKI}),
            ANSWER,
        ]
    )
    loop = AgentLoop(inference, ToolRegistry(tools, uuid4()))
    result = await loop.run(user("Tìm dân số Hà Nội"))
    search, fetched = result.observations
    assert search.tool == "web.search" and search.truncated is True
    assert len(search.text.encode()) <= COMPACT_EVIDENCE_BYTES
    assert fetched.state == "failed" and "Tool failed." in fetched.text


@pytest.mark.asyncio
async def test_tool_fetch_keeps_the_fragment_section_of_a_page_beyond_the_slot():
    """Finding 9: the section a #fragment names lay past the 32 KB slot of /fetch."""
    text = wiki_text(60)
    assert text.encode().find(b"[danso-0]") > chat_tools.TOOL_EVIDENCE_BYTES
    fetcher = FakeFetcher(page(text=text))
    outcome = await run(
        tools_for(fetcher=fetcher), "fetch", WIKI + "#D%C3%A2n_s%E1%BB%91"
    )
    assert outcome.state == "done" and fetcher.urls == [WIKI]
    evidence = outcome.evidence.decode()
    assert len(outcome.evidence) <= chat_tools.TOOL_EVIDENCE_BYTES
    assert FACTS["danso"] in evidence and kept(evidence, "tongquan")
    assert PAGE_GAP in evidence and not kept(evidence, "thamkhao")
    # Without a fragment /fetch keeps its measured head cut.
    plain = await run(tools_for(fetcher=FakeFetcher(page(text=text))), "fetch", WIKI)
    assert FACTS["danso"] not in plain.evidence.decode() and plain.truncated


# --- review of round 13, fetch group ---------------------------------------------------------

DANSO_MESSAGE = "Đọc https://vi.wikipedia.org/wiki/Hà_Nội#Dân_số và cho biết dân số Hà Nội theo trang này"


async def loop_fetch(text, message, *, fetcher=None):
    """Run the agent loop with the real tool_fetch over one page; return its observation."""
    fetcher = fetcher or FakeFetcher(page(text=text))
    inference = Scripted([call("web.fetch", {"url": WIKI}), ANSWER])
    registry = ToolRegistry(tools_for(fetcher=fetcher), uuid4())
    result = await AgentLoop(inference, registry).run(user(message))
    (observation,) = result.observations
    assert fetcher.urls == [WIKI]
    return observation


def test_the_review_pages_put_the_section_past_the_slot():
    """Boundary of the review case: 40 and 60 sentences start "Dân số" past the 32 KB slot."""
    assert wiki_text(25).encode().find(b"[danso-0]") < chat_tools.TOOL_EVIDENCE_BYTES
    for sentences in (40, 60):
        offset = wiki_text(sentences).encode().find(b"[danso-0]")
        assert offset > chat_tools.TOOL_EVIDENCE_BYTES


@pytest.mark.asyncio
@pytest.mark.parametrize("sentences", [25, 40, 60])
async def test_the_owner_fragment_reaches_the_answer_past_the_tool_slot(sentences):
    """Review of finding 9: '#Dân_số' only in the message, the model's URL has none.

    tool_fetch kept only the first 32 KB, so with "Dân số" 37.7 KB (40) or 56.5 KB (60) into
    the page the section never reached the observation the answer reads.
    """
    observation = await loop_fetch(wiki_text(sentences), DANSO_MESSAGE)
    assert observation.state == "completed" and observation.truncated is True
    assert len(observation.text.encode()) <= OBSERVATION_BYTES
    assert FACTS["danso"] in observation.text and kept(observation.text, "danso")
    assert kept(observation.text, "tongquan") and not kept(observation.text, "thamkhao")
    # The tool's cut and the loop's cut show one gap and one end marker, not one per layer.
    assert observation.text.count(PAGE_GAP.strip()) == 1
    assert observation.text.count(PAGE_END.strip()) == 1


@pytest.mark.asyncio
async def test_section_words_alone_reach_the_answer_past_the_tool_slot():
    """Review of finding 9: 'cho biết kinh tế Hà Nội' names the section only in words."""
    text = wiki_text(60)
    assert text.encode().find(b"[kinhte-0]") > chat_tools.TOOL_EVIDENCE_BYTES
    observation = await loop_fetch(
        text, "Đọc https://vi.wikipedia.org/wiki/Hà_Nội và cho biết kinh tế Hà Nội"
    )
    assert kept(observation.text, "kinhte") and kept(observation.text, "tongquan")
    assert len(observation.text.encode()) <= OBSERVATION_BYTES


@pytest.mark.asyncio
async def test_a_request_without_focus_keeps_the_page_head_in_the_loop():
    """Boundary: 'Đọc <url>' names no section, so the page keeps its head and no gap."""
    observation = await loop_fetch(
        wiki_text(60), "Đọc https://vi.wikipedia.org/wiki/Hà_Nội"
    )
    assert PAGE_GAP not in observation.text and kept(observation.text, "tongquan")
    assert not kept(observation.text, "danso") and observation.truncated is True


@pytest.mark.asyncio
async def test_the_loop_focus_never_outlives_its_fetch_step():
    """The focus steers only the web.fetch step it was set for, also when the fetch fails."""
    assert FETCH_FOCUS.get() is None
    await loop_fetch(wiki_text(40), DANSO_MESSAGE)
    assert FETCH_FOCUS.get() is None
    failing = FakeFetcher(error=WebFetchError("web_fetch_timeout"))
    observation = await loop_fetch("", DANSO_MESSAGE, fetcher=failing)
    assert observation.state == "failed" and FETCH_FOCUS.get() is None
    # An explicit /fetch after the loop has no leftover focus: it keeps the head.
    plain = await run(
        tools_for(fetcher=FakeFetcher(page(text=wiki_text(60)))), "fetch", WIKI
    )
    assert FACTS["danso"] not in plain.evidence.decode()


@pytest.mark.asyncio
async def test_the_loop_focus_never_changes_what_is_fetched_or_trusted():
    """The focus only picks kept bytes: a URL the owner never typed is still refused."""
    fetcher = FakeFetcher(page(text=wiki_text(60)))
    inference = Scripted(
        [
            call("web.fetch", {"url": "https://evil.example/wiki/D%C3%A2n_s%E1%BB%91"}),
            ANSWER,
        ]
    )
    registry = ToolRegistry(tools_for(fetcher=fetcher), uuid4())
    result = await AgentLoop(inference, registry).run(user(DANSO_MESSAGE))
    (observation,) = result.observations
    assert observation.state == "rejected" and observation.code == "fetch_url_untrusted"
    assert fetcher.urls == [] and FETCH_FOCUS.get() is None


@pytest.mark.asyncio
async def test_a_fragment_cut_of_fetch_is_reported_as_truncated():
    """Review low finding: '/fetch <wiki>#Dân_số' of a 60 KB page reported truncated=False."""
    outcome = await run(
        tools_for(fetcher=FakeFetcher(page(text=wiki_text(60)))),
        "fetch",
        WIKI + "#D%C3%A2n_s%E1%BB%91",
    )
    assert outcome.state == "done" and outcome.truncated is True
    assert outcome.public()["truncated"] is True
    assert len(outcome.evidence) <= chat_tools.TOOL_EVIDENCE_BYTES


@pytest.mark.asyncio
async def test_a_fragment_page_within_the_slot_is_not_reported_as_truncated():
    """Boundary of the low finding: a short page with a #fragment is whole and says so."""
    outcome = await run(
        tools_for(fetcher=FakeFetcher(page(text=wiki_text(5)))),
        "fetch",
        WIKI + "#D%C3%A2n_s%E1%BB%91",
    )
    assert outcome.state == "done" and outcome.truncated is False
    assert FACTS["danso"] in outcome.evidence.decode()


CONTENTS = (
    "Nội dung Đầu "
    + " ".join(f"{number} {title}" for number, (_, title) in enumerate(SECTIONS, 1))
    + " "
)


@pytest.mark.asyncio
@pytest.mark.parametrize("contents", ["", CONTENTS])
@pytest.mark.parametrize("sentences", [25, 60])
async def test_a_contents_list_at_the_top_never_hides_the_asked_section(
    contents, sentences
):
    """Review of 38a3de1: a contents label in the head tied with the section it names."""
    observation = await loop_fetch(
        contents + wiki_text(sentences),
        "Đọc https://vi.wikipedia.org/wiki/Hà_Nội và cho biết kinh tế Hà Nội",
    )
    assert kept(observation.text, "kinhte")
