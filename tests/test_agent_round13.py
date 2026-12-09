"""Round 13 audit fixes in the O2 loop: rejected steps, unread typed URLs and two files.

Findings 3-6 (2026-12-05), reproduced with a real AgentLoop and fake inference:
- 3: a rejected step (repeat or untrusted fetch URL) took away the creation tools the read
  before it had kept, so the requested file was never created.
- 4: after a failed web.search the failure rule ordered an empty file although web.fetch of
  the URL the owner typed was offered and untried.
- 5: a request naming two URLs could read only the first page.
- 6: "a Word report and an Excel file" created only the Word file, and nothing told the
  reply that the Excel file was never made.
"""

from types import SimpleNamespace

import pytest

from apps.harness import routes as harness_routes
from apps.harness.inference import (
    COMPUTE_RULE,
    CREATE_AFTER_FAILURE_RULE,
    CREATE_AFTER_FAILURE_URL_RULE,
    CREATE_AFTER_READS_RULE,
    CREATE_NEXT_FILE_RULE,
    CREATE_TOOL_NAMES,
    build_action_request,
    compute_step,
    create_after_failure,
    create_after_reads,
    create_next_file,
)
from src.application.services.agent_loop import (
    CREATION_KINDS,
    MAX_FETCHES,
    UNMADE_NOTE,
    AgentLoop,
    alternative_files,
    latest_owner_urls,
    next_catalog,
    unread_owner_urls,
)
from src.application.services.fetch_provenance import owner_targets
from src.application.services.tool_registry import (
    CREATE_TOOLS,
    UNSOURCED_NOTE,
    CreationFlags,
)
from tests.test_agent_create_tools import (
    READ_TOOLS,
    ReadyTools,
    Scripted,
    answer,
    call,
    full_registry,
    names,
)

XLSX = "sheet.create_xlsx"
DOCX = "doc.create_docx"
TWO_URLS = "So sánh giá trên https://a.vn/p và https://b.vn/p rồi tạo file Excel"

UNREAD_URL = "[Host: unread URL]"


def catalog_with(*creation):
    """The measured read catalog plus the given creation tools (the requested kinds)."""
    return [{"name": name, "effect": "R"} for name in READ_TOOLS] + [
        {"name": name, "effect": "A"} for name in creation
    ]


def fetch(url, state="completed", code=None):
    return {"tool": "web.fetch", "args": {"url": url}, "state": state, "code": code}


def user(text):
    return [{"role": "user", "content": text}]


def host_text(messages, catalog, history):
    content, _, _ = build_action_request(
        messages, catalog=catalog, action_history=history
    )
    return content[-1]["content"]


def error(code):
    failure = RuntimeError(code)
    failure.code = code
    return failure


def registry_for(*requested, outcomes=None):
    """A production-shaped registry offering only the requested kinds; reads are scripted."""
    tools = ReadyTools(CREATE_TOOLS.values())
    registry = full_registry(
        tools,
        creation=CreationFlags(
            documents=True, image=True, requested=frozenset(requested)
        ),
    )
    original = registry.execute
    executed = []

    async def execute(name, args):
        executed.append((name, args))
        if name in CREATE_TOOLS:
            return await original(name, args)
        outcome = outcomes[name].pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    registry.execute = execute
    return tools, registry, executed


def unmade(*kinds):
    return UNMADE_NOTE.format(kinds=", ".join(CREATION_KINDS[name] for name in kinds))


def test_creation_kinds_name_every_creation_tool():
    from src.application.services import capabilities

    assert set(CREATION_KINDS) == set(CREATE_TOOLS) == set(CREATE_TOOL_NAMES)
    assert CREATION_KINDS == capabilities.creation_kinds()


# --- finding 3: a rejected step unlocks nothing and removes nothing -------------------------


@pytest.mark.parametrize(
    "history, offered",
    [
        # Case B: a completed search, then a refused shortened hit URL.
        (
            [
                {"tool": "web.search", "state": "completed"},
                fetch(
                    "https://example.com/iphone-16", "rejected", "fetch_url_untrusted"
                ),
            ],
            ["web.fetch", XLSX],
        ),
        # Case A: the owner URL fails, then its identical retry is refused as a repeat.
        (
            [
                fetch("https://sjc.com.vn/gia-vang", "failed", "web_fetch_timeout"),
                fetch("https://sjc.com.vn/gia-vang", "rejected", "repeated_action"),
            ],
            [XLSX],
        ),
        # A failed calc after a read, then the same expression refused as a repeat.
        (
            [
                {"tool": "file.read_range", "state": "completed"},
                {"tool": "calc", "state": "failed", "code": "calc_invalid"},
                {"tool": "calc", "state": "rejected", "code": "repeated_action"},
            ],
            [XLSX],
        ),
    ],
)
def test_a_rejected_step_keeps_the_creation_tools_the_read_kept(history, offered):
    """Audit finding 3, cases A, B and the calc repeat: the catalog was [] or [web.fetch]."""
    catalog = catalog_with(XLSX)
    after = names(next_catalog(catalog, history))
    assert after == offered
    # Nothing beyond what the step before the rejection offered.
    before = names(next_catalog(catalog, history[:-1]))
    assert set(after) <= set(before)


def test_a_rejected_step_spends_a_read_tool_on_its_second_failure():
    """The rejection still counts: a failed fetch plus a refused fetch spends web.fetch."""
    history = [
        fetch("https://sjc.com.vn/gia-vang", "failed"),
        fetch("https://www.sjc.com.vn/gia-vang", "rejected", "fetch_url_untrusted"),
    ]
    assert "web.fetch" not in names(next_catalog(catalog_with(XLSX), history))


def test_a_rejection_with_no_executed_step_keeps_the_first_catalog():
    """Boundary: with nothing executed before it, a rejection offers the first step's
    catalog again (sweep 2026-12-05: it used to narrow to ["web.fetch"], dropping the
    web.search and creation tool step 0 had offered); no creation rule is shown."""
    history = [fetch("https://evil.example/x", "rejected", "fetch_url_untrusted")]
    assert names(next_catalog(catalog_with(XLSX), history)) == READ_TOOLS + [XLSX]
    assert not create_after_failure(catalog_with(XLSX), history)
    assert not create_after_reads([{"name": XLSX, "effect": "A"}], history)


def test_the_rules_look_past_a_trailing_rejected_step():
    """Audit finding 3: both creation rules checked only action_history[-1]."""
    failed = [
        fetch("https://sjc.com.vn/gia-vang", "failed"),
        fetch("https://sjc.com.vn/gia-vang", "rejected", "repeated_action"),
    ]
    catalog = next_catalog(catalog_with(XLSX), failed)
    assert create_after_failure(catalog, failed)
    text = host_text(
        user("Đọc https://sjc.com.vn/gia-vang rồi tạo file Excel"), catalog, failed
    )
    assert CREATE_AFTER_FAILURE_RULE in text
    read = [
        {"tool": "web.search", "state": "completed"},
        fetch("https://example.com/a"),
        fetch("https://example.com/a", "rejected", "repeated_action"),
    ]
    catalog = next_catalog(catalog_with(XLSX), read)
    assert names(catalog) == [XLSX]
    assert create_after_reads(catalog, read)
    assert CREATE_AFTER_READS_RULE in host_text(
        user("Tìm rồi làm Excel"), catalog, read
    )
    computed = [
        {"tool": "file.read_range", "state": "completed"},
        {"tool": "file.read_range", "state": "rejected", "code": "repeated_action"},
    ]
    offered = next_catalog(catalog_with(), computed, calc_after_reads=True)
    assert names(offered) == ["calc"] and compute_step(offered, computed)


@pytest.mark.asyncio
async def test_a_refused_identical_fetch_retry_still_creates_the_file():
    """Audit finding 3 case A through the loop: the file is created, with the unsourced note."""
    url = "https://sjc.com.vn/gia-vang"
    tools, registry, executed = registry_for(
        XLSX, outcomes={"web.fetch": [error("web_fetch_timeout")]}
    )
    inference = Scripted(
        [
            call("web.fetch", {"url": url}),
            call("web.fetch", {"url": url}),
            call(XLSX, {"request": "Bảng giá vàng SJC"}),
            answer("Đã tạo."),
        ]
    )
    result = await AgentLoop(inference, registry, decision_only=True).run(
        user(f"Đọc {url} rồi tạo file Excel bảng giá vàng")
    )
    assert inference.catalogs[2] == [XLSX]
    assert [name for name, _ in executed] == ["web.fetch", XLSX]
    assert result.observations[1].code == "repeated_action"
    assert [row["name"] for row in result.artifacts] == ["xlsx.out"]
    # The planner still learns that the read it depended on failed.
    assert tools.calls[0][1].argument.endswith(UNSOURCED_NOTE)


@pytest.mark.asyncio
async def test_a_refused_search_hit_copy_still_offers_the_file():
    """Audit finding 3 case B through the loop; the provenance check itself is unchanged."""
    hit = "https://example.com/iphone-16-gia"
    tools, registry, executed = registry_for(
        XLSX,
        outcomes={"web.search": [SimpleNamespace(text=f"[S1] {hit}", urls=(hit,))]},
    )
    inference = Scripted(
        [
            call("web.search", {"query": "giá iPhone 16"}),
            call("web.fetch", {"url": "https://example.com/iphone-16"}),
            call(XLSX, {"request": "Bảng so sánh giá iPhone 16"}),
            answer("Đã tạo."),
        ]
    )
    result = await AgentLoop(inference, registry, decision_only=True).run(
        user("Tìm giá iPhone 16 rồi tạo file Excel so sánh")
    )
    assert inference.catalogs[2] == ["web.fetch", XLSX]
    # The shortened URL never reached the fetcher.
    assert [name for name, _ in executed] == ["web.search", XLSX]
    assert result.steps[1]["code"] == "fetch_url_untrusted"
    assert [row["name"] for row in result.artifacts] == ["xlsx.out"]
    assert UNSOURCED_NOTE not in tools.calls[0][1].argument


# --- finding 4: a typed URL is fetched before an empty file is made --------------------------


def test_a_failed_search_with_an_untried_typed_url_asks_for_the_fetch():
    """Audit finding 4: the failure rule ordered an empty file instead of the trusted fetch."""
    messages = user(
        "Tìm giá vàng SJC hôm nay trên https://sjc.com.vn rồi lập bảng Excel"
    )
    history = [{"tool": "web.search", "state": "failed", "code": "search_rate_limited"}]
    catalog = next_catalog(catalog_with(XLSX), history)
    assert names(catalog) == ["web.search", "web.fetch", XLSX]
    text = host_text(messages, catalog, history)
    assert CREATE_AFTER_FAILURE_URL_RULE in text
    assert CREATE_AFTER_FAILURE_RULE not in text
    # Once that page was tried and failed too, the empty-file rule applies (bare host form
    # or its "www." form alike).
    for url in ("https://sjc.com.vn", "https://www.sjc.com.vn/"):
        tried = [*history, fetch(url, "failed", "web_fetch_timeout")]
        catalog = next_catalog(catalog_with(XLSX), tried)
        text = host_text(messages, catalog, tried)
        assert CREATE_AFTER_FAILURE_RULE in text
        assert CREATE_AFTER_FAILURE_URL_RULE not in text


@pytest.mark.parametrize(
    "messages",
    [
        # No URL: the measured rule (§19 item 8) is unchanged.
        user("Làm bảng tính Excel so sánh giá 5 mẫu điện thoại"),
        # A URL from an earlier turn is not a pending read of this request.
        [
            {"role": "user", "content": "Đọc https://sjc.com.vn giúp mình"},
            {"role": "assistant", "content": "Đã đọc."},
            {"role": "user", "content": "Tìm giá vàng hôm nay rồi lập bảng Excel"},
        ],
    ],
)
def test_the_empty_file_rule_stays_without_an_untried_typed_url(messages):
    history = [{"tool": "web.search", "state": "failed", "code": "search_rate_limited"}]
    catalog = next_catalog(catalog_with(XLSX), history)
    text = host_text(messages, catalog, history)
    assert CREATE_AFTER_FAILURE_RULE in text
    assert CREATE_AFTER_FAILURE_URL_RULE not in text


def test_the_fetch_rule_needs_web_fetch_offered():
    messages = user("Tìm giá vàng trên https://sjc.com.vn rồi lập bảng Excel")
    history = [{"tool": "web.search", "state": "failed", "code": "x"}]
    catalog = [{"name": "web.search", "effect": "R"}, {"name": XLSX, "effect": "A"}]
    text = host_text(messages, catalog, history)
    assert CREATE_AFTER_FAILURE_RULE in text
    assert CREATE_AFTER_FAILURE_URL_RULE not in text


# --- finding 5: every typed URL may be read, up to MAX_FETCHES -------------------------------


def test_a_second_typed_url_is_offered_after_the_first_page():
    """Audit finding 5: after fetching https://a.vn/p, https://b.vn/p was never offered."""
    owner = latest_owner_urls(user(TWO_URLS))
    first = [fetch("https://a.vn/p")]
    offered = names(next_catalog(catalog_with(XLSX), first, owner_urls=owner))
    assert offered == ["web.fetch", XLSX]
    computing = names(next_catalog(catalog_with(XLSX), first, True, owner_urls=owner))
    assert computing == ["calc", "web.fetch", XLSX]
    both = [*first, fetch("https://b.vn/p")]
    assert names(next_catalog(catalog_with(XLSX), both, owner_urls=owner)) == [XLSX]


@pytest.mark.parametrize(
    "text",
    [
        "Đọc https://a.vn/p rồi tạo file Excel",
        # Trailing punctuation and a bare host's "www." form name the same page.
        "Đọc https://a.vn/p. rồi tạo file Excel",
        "Đọc a.vn rồi tạo file Excel",
    ],
)
def test_a_single_typed_url_keeps_the_measured_catalog(text):
    """Boundary: one typed page leaves no unread page once it was fetched."""
    owner = latest_owner_urls(user(text))
    url = "https://a.vn/p" if "/p" in text else "https://www.a.vn"
    history = [fetch(url)]
    assert not unread_owner_urls(owner, history)
    assert names(next_catalog(catalog_with(XLSX), history, owner_urls=owner)) == [XLSX]
    catalog = next_catalog(catalog_with(XLSX), history, owner_urls=owner)
    assert CREATE_AFTER_READS_RULE in host_text(user(text), catalog, history)


def test_search_hits_never_unlock_a_second_fetch():
    """The measured search-then-open flow is unchanged: hits are not typed URLs."""
    history = [{"tool": "web.search", "state": "completed"}, fetch("https://x.vn/1")]
    owner = latest_owner_urls(user("Tìm giá vàng rồi mở kết quả"))
    assert names(next_catalog(catalog_with(), history, owner_urls=owner)) == []


def test_fetches_stop_at_the_cap():
    text = " ".join(f"https://s{index}.vn/p" for index in range(MAX_FETCHES + 2))
    owner = latest_owner_urls(user("So sánh " + text))
    history = [fetch(f"https://s{index}.vn/p") for index in range(MAX_FETCHES - 1)]
    assert "web.fetch" in names(next_catalog(catalog_with(), history, owner_urls=owner))
    history.append(fetch(f"https://s{MAX_FETCHES - 1}.vn/p"))
    assert unread_owner_urls(owner, history)
    assert "web.fetch" not in names(
        next_catalog(catalog_with(), history, owner_urls=owner)
    )


def test_a_second_failed_fetch_still_spends_web_fetch():
    owner = latest_owner_urls(
        user("Đọc https://a.vn/p, https://b.vn/p và https://c.vn/p")
    )
    history = [fetch("https://a.vn/p", "failed"), fetch("https://b.vn/p", "failed")]
    assert "web.fetch" not in names(
        next_catalog(catalog_with(XLSX), history, owner_urls=owner)
    )


def test_the_unread_url_rule_comes_before_compute_and_then_stops():
    messages = user(TWO_URLS)
    owner = latest_owner_urls(messages)
    first = [fetch("https://a.vn/p")]
    catalog = next_catalog(catalog_with(XLSX), first, True, owner_urls=owner)
    text = host_text(messages, catalog, first)
    assert UNREAD_URL in text and COMPUTE_RULE not in text
    # The rule names the owner-typed page still to read, not the one already read.
    assert "and https://b.vn/p is still unread" in text
    both = [*first, fetch("https://b.vn/p")]
    catalog = next_catalog(catalog_with(XLSX), both, True, owner_urls=owner)
    text = host_text(messages, catalog, both)
    assert UNREAD_URL not in text and COMPUTE_RULE in text
    # A single typed URL never shows the rule.
    single = user("Đọc https://a.vn/p rồi tạo file Excel")
    catalog = next_catalog(
        catalog_with(XLSX), first, True, owner_urls=owner_targets("")
    )
    assert UNREAD_URL not in host_text(single, catalog, first)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "refused, code",
    [
        # An identical URL is still a repeat, never a second request.
        ("https://a.vn/p", "repeated_action"),
        # A URL the owner never typed is still refused without a request.
        ("https://c.vn/p", "fetch_url_untrusted"),
    ],
)
async def test_two_typed_urls_are_both_read_and_refusals_stay(refused, code):
    """Audit finding 5 through the loop, with provenance and repeat checks unchanged."""
    tools, registry, executed = registry_for(
        XLSX,
        outcomes={
            "web.fetch": [SimpleNamespace(text="A 10"), SimpleNamespace(text="B 12")]
        },
    )
    inference = Scripted(
        [
            call("web.fetch", {"url": "https://a.vn/p"}),
            call("web.fetch", {"url": refused}),
            call("web.fetch", {"url": "https://b.vn/p"}),
            call(XLSX, {"request": "So sánh giá A 10, B 12"}),
            answer("Đã tạo."),
        ]
    )
    result = await AgentLoop(inference, registry, decision_only=True).run(
        user(TWO_URLS)
    )
    assert [args.get("url") for name, args in executed if name == "web.fetch"] == [
        "https://a.vn/p",
        "https://b.vn/p",
    ]
    assert result.observations[1].code == code
    assert inference.catalogs[1] == inference.catalogs[2] == ["web.fetch", XLSX]
    assert inference.catalogs[3] == [XLSX]
    assert [row["name"] for row in result.artifacts] == ["xlsx.out"]
    assert "[Host note" not in result.observations[-1].text


# --- finding 6: every requested file kind may be created -------------------------------------


def test_a_creation_step_keeps_the_other_requested_kinds():
    """Audit finding 6: next_catalog returned () after the Word step."""
    catalog = catalog_with(DOCX, XLSX) + [{"name": "mcp.write_note", "effect": "A"}]
    for state in ("completed", "failed"):
        history = [{"tool": DOCX, "state": state}]
        assert names(next_catalog(catalog, history, more_files=True)) == [XLSX]
        # Without more_files (alternatives, round 13 review) the answer follows.
        assert next_catalog(catalog, history) == ()
        history = [{"tool": "web.search", "state": "completed"}, *history]
        assert names(next_catalog(catalog, history, more_files=True)) == [XLSX]
    both = [{"tool": DOCX, "state": "completed"}, {"tool": XLSX, "state": "completed"}]
    assert next_catalog(catalog, both, more_files=True) == ()
    # One requested kind: the answer follows, as measured.
    assert (
        next_catalog(catalog_with(DOCX), [{"tool": DOCX, "state": "completed"}]) == ()
    )


def test_the_next_file_rule_follows_a_creation_with_only_creation_left():
    history = [{"tool": DOCX, "state": "completed"}]
    catalog = next_catalog(catalog_with(DOCX, XLSX), history, more_files=True)
    assert create_next_file(catalog, history)
    text = host_text(
        user("Tạo file Word báo cáo và file Excel số liệu"), catalog, history
    )
    assert CREATE_NEXT_FILE_RULE in text and CREATE_AFTER_READS_RULE not in text
    assert not create_next_file((), history)
    read = [{"tool": "web.search", "state": "completed"}, fetch("https://x.vn")]
    assert not create_next_file(next_catalog(catalog_with(DOCX), read), read)
    assert not create_next_file(catalog_with(DOCX), [])


@pytest.mark.asyncio
async def test_a_word_and_excel_request_creates_both_files():
    """Audit finding 6 through the loop: both files, and no host note."""
    tools, registry, _ = registry_for(DOCX, XLSX, outcomes={})
    inference = Scripted(
        [
            call(DOCX, {"request": "Báo cáo doanh thu quý 3"}),
            call(XLSX, {"request": "Số liệu chi tiết doanh thu quý 3"}),
            answer("Đã tạo hai tệp."),
        ]
    )
    result = await AgentLoop(inference, registry, decision_only=True).run(
        user(
            "Tạo một file Word báo cáo doanh thu quý 3 và một file Excel số liệu chi tiết"
        )
    )
    assert inference.catalogs[1] == [XLSX]
    assert [row["name"] for row in result.artifacts] == ["docx.out", "xlsx.out"]
    assert all(
        "[Host note: the user's message also asked" not in item.text
        for item in result.observations
    )


@pytest.mark.asyncio
async def test_an_uncreated_requested_kind_is_named_for_the_reply():
    """Audit finding 6: the reply only saw "the file was created" for the Word step."""
    tools, registry, _ = registry_for(DOCX, XLSX, outcomes={})
    inference = Scripted([call(DOCX, {"request": "Báo cáo"}), answer("Xong.")])
    result = await AgentLoop(inference, registry, decision_only=True).run(
        user("Tạo một file Word báo cáo và một file Excel số liệu")
    )
    assert result.observations[0].text.endswith(unmade(XLSX))
    # The note reaches the reply's first evidence slot.
    final = harness_routes.agent_answer_options({}, result)
    assert final["evidence"][0].decode().endswith(unmade(XLSX))


@pytest.mark.asyncio
async def test_a_read_then_answer_names_the_file_that_was_not_made():
    tools, registry, _ = registry_for(
        XLSX, outcomes={"web.search": [SimpleNamespace(text="[S1] x", urls=())]}
    )
    inference = Scripted([call("web.search", {"query": "giá"}), answer("Giá là ...")])
    result = await AgentLoop(inference, registry, decision_only=True).run(
        user("Tìm giá vàng rồi làm bảng Excel")
    )
    assert result.observations[0].text.endswith(unmade(XLSX))
    assert tools.calls == []


@pytest.mark.asyncio
async def test_no_note_without_a_request_for_a_file_or_without_an_executed_step():
    """Boundary: nothing requested, or nothing executed (the reply then reads no result)."""
    _, registry, _ = registry_for(
        outcomes={"web.search": [SimpleNamespace(text="[S1] x", urls=())]}
    )
    inference = Scripted([call("web.search", {"query": "giá"}), answer("Giá là ...")])
    result = await AgentLoop(inference, registry, decision_only=True).run(
        user("Tìm giá vàng")
    )
    assert "[Host note" not in result.observations[0].text
    _, registry, _ = registry_for(XLSX, outcomes={})
    result = await AgentLoop(
        Scripted([answer("...")]), registry, decision_only=True
    ).run(user("Làm bảng Excel"))
    assert result.observations == []


@pytest.mark.asyncio
async def test_a_second_file_after_a_failed_read_keeps_the_unsourced_note():
    """The planner of the second file also learns that the read it depended on failed."""
    tools, registry, _ = registry_for(
        DOCX, XLSX, outcomes={"web.search": [error("web_search_provider_unavailable")]}
    )
    inference = Scripted(
        [
            call("web.search", {"query": "doanh thu"}),
            call(DOCX, {"request": "Báo cáo doanh thu"}),
            call(XLSX, {"request": "Số liệu doanh thu"}),
            answer("Đã tạo."),
        ]
    )
    await AgentLoop(inference, registry, decision_only=True).run(
        user("Tìm doanh thu rồi tạo file Word báo cáo và file Excel số liệu")
    )
    assert [item[1].name for item in tools.calls] == ["docx", "xlsx"]
    assert all(item[1].argument.endswith(UNSOURCED_NOTE) for item in tools.calls)


# --- round 13 review: file names are not unread pages; alternatives ask for one file -------

CSV = "file.create_csv"


@pytest.mark.parametrize(
    "text, typed",
    [
        (
            "Đọc https://sjc.com.vn/gia-vang rồi tạo file Excel giavang.xlsx",
            {"https://sjc.com.vn/gia-vang"},
        ),
        ("Tìm giá vàng SJC hôm nay rồi tạo file giavang.xlsx", set()),
        ("Tóm tắt hướng dẫn Node.js vào report.md và data.csv", set()),
        # A bare host is left out too; an http(s) URL ending in a file name still counts.
        ("Đọc sjc.com.vn rồi lập bảng Excel", set()),
        # Both trimmed forms are kept, as owner_targets does; page_key counts one page.
        (
            "Đọc https://example.com/data.csv.",
            {"https://example.com/data.csv", "https://example.com/data.csv."},
        ),
    ],
)
def test_only_typed_http_urls_are_unread_pages(text, typed):
    """Round 13 review (a, b): "giavang.xlsx" became https://giavang.xlsx/, an unread page."""
    assert latest_owner_urls(user(text)) == typed
    assert len(unread_owner_urls(typed, [])) <= 1


def test_bare_hosts_stay_trusted_for_web_fetch():
    """Boundary: only the unread-page set narrows; fetch provenance is unchanged."""
    text = "Đọc sjc.com.vn rồi tạo file giavang.xlsx"
    assert {"https://sjc.com.vn/", "https://giavang.xlsx/"} <= owner_targets(text)
    assert not latest_owner_urls(user(text))


def test_a_typed_url_plus_a_file_name_keeps_the_measured_reads_rule():
    """Round 13 review (a): web.fetch stayed offered with UNREAD_URL_RULE after the page."""
    messages = user("Đọc https://sjc.com.vn/gia-vang rồi tạo file Excel giavang.xlsx")
    owner = latest_owner_urls(messages)
    history = [fetch("https://sjc.com.vn/gia-vang")]
    catalog = next_catalog(catalog_with(XLSX), history, owner_urls=owner)
    assert names(catalog) == [XLSX]
    text = host_text(messages, catalog, history)
    assert CREATE_AFTER_READS_RULE in text and UNREAD_URL not in text


@pytest.mark.asyncio
async def test_a_read_page_plus_a_file_name_creates_a_sourced_file():
    """Round 13 review (a) through the loop: no bogus fetch, so no unsourced note."""
    tools, registry, executed = registry_for(
        XLSX, outcomes={"web.fetch": [SimpleNamespace(text="SJC 80")]}
    )
    inference = Scripted(
        [
            call("web.fetch", {"url": "https://sjc.com.vn/gia-vang"}),
            call(XLSX, {"request": "Bảng giá vàng SJC 80"}),
            answer("Đã tạo."),
        ]
    )
    result = await AgentLoop(inference, registry, decision_only=True).run(
        user("Đọc https://sjc.com.vn/gia-vang rồi tạo file Excel giavang.xlsx")
    )
    assert inference.catalogs[1] == [XLSX]
    assert [name for name, _ in executed] == ["web.fetch", XLSX]
    assert [row["name"] for row in result.artifacts] == ["xlsx.out"]
    assert not tools.calls[0][1].argument.endswith(UNSOURCED_NOTE)


@pytest.mark.parametrize(
    "text",
    [
        "Tìm giá vàng SJC hôm nay rồi tạo file giavang.xlsx",
        "Tìm giá vàng SJC hôm nay rồi tạo file Excel",
        "Tìm hướng dẫn Node.js rồi lập bảng Excel",
        "Tìm giá vàng trên sjc.com.vn rồi lập bảng Excel",
    ],
)
def test_a_failed_search_with_a_file_name_keeps_the_measured_failure_rule(text):
    """Round 13 review (b): CREATE_AFTER_FAILURE_URL_RULE replaced §19 item 8's rule."""
    messages = user(text)
    history = [{"tool": "web.search", "state": "failed", "code": "search_rate_limited"}]
    catalog = next_catalog(
        catalog_with(XLSX), history, owner_urls=latest_owner_urls(messages)
    )
    text = host_text(messages, catalog, history)
    assert CREATE_AFTER_FAILURE_RULE in text
    assert CREATE_AFTER_FAILURE_URL_RULE not in text


ALTERNATIVES = [
    "Tạo file Excel hoặc CSV bảng giá vàng từ dữ liệu sau: SJC 80, PNJ 79",
    "Tạo file Excel hay CSV bảng giá vàng: SJC 80, PNJ 79",
    "Create an Excel or CSV file of these gold prices: SJC 80, PNJ 79",
    "Make a CSV, or an Excel file if you prefer: SJC 80, PNJ 79",
    "Tạo file Excel, nếu không được thì tạo CSV: SJC 80, PNJ 79",
    "Xuất bảng giá vàng ra Excel/CSV: SJC 80, PNJ 79",
    "TẠO FILE EXCEL HOẶC CSV: SJC 80, PNJ 79",
]


@pytest.mark.parametrize("text", ALTERNATIVES)
def test_alternative_kinds_are_detected(text):
    assert alternative_files(user(text))


@pytest.mark.parametrize(
    "text",
    [
        "Tạo một file Word báo cáo doanh thu quý 3 và một file Excel số liệu chi tiết",
        "Create a Word report and an Excel file with the figures",
        # Words inside a typed URL are not the owner's wording.
        "Đọc https://or.example/hoac-hay rồi tạo file Word và file Excel",
        "",
    ],
)
def test_separate_files_are_not_alternatives(text):
    """Boundary: the measured two-file request keeps both files (audit finding 6)."""
    assert not alternative_files(user(text) if text else [])


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ALTERNATIVES[:5])
async def test_alternative_kinds_create_one_file_and_no_unmade_note(text):
    """Round 13 review: "Excel hoặc CSV" then offered CSV with CREATE_NEXT_FILE_RULE and,
    when the model answered, a note claiming the CSV file was also asked for."""
    _, registry, _ = registry_for(XLSX, CSV, outcomes={})
    inference = Scripted([call(XLSX, {"request": "Bảng giá vàng"}), answer("Đã tạo.")])
    result = await AgentLoop(inference, registry, decision_only=True).run(user(text))
    assert inference.catalogs[1] == []
    assert [row["name"] for row in result.artifacts] == ["xlsx.out"]
    assert all("[Host note" not in item.text for item in result.observations)


def test_alternative_kinds_never_get_the_next_file_rule():
    """Defence in depth: even a catalog holding the other kind gets no next-file order."""
    history = [{"tool": XLSX, "state": "completed"}]
    catalog = [{"name": CSV, "effect": "A"}]
    assert create_next_file(catalog, history)
    assert CREATE_NEXT_FILE_RULE not in host_text(
        user(ALTERNATIVES[0]), catalog, history
    )
    assert CREATE_NEXT_FILE_RULE in host_text(
        user("Tạo file Excel và file CSV bảng giá vàng"), catalog, history
    )


@pytest.mark.asyncio
async def test_alternative_kinds_with_no_file_are_named_as_alternatives():
    """Boundary: when neither alternative was created the reply still learns it, as "or"."""
    tools, registry, _ = registry_for(
        XLSX, CSV, outcomes={"web.search": [SimpleNamespace(text="[S1] x", urls=())]}
    )
    inference = Scripted([call("web.search", {"query": "giá"}), answer("Giá là ...")])
    result = await AgentLoop(inference, registry, decision_only=True).run(
        user("Tìm giá vàng rồi làm file Excel hoặc CSV")
    )
    note = UNMADE_NOTE.format(kinds="Excel (.xlsx) or CSV (.csv)")
    assert result.observations[0].text.endswith(note)
    assert tools.calls == []


@pytest.mark.asyncio
async def test_a_declined_second_page_reaches_the_reply_as_unread():
    """Review of 546c661: the model may leave a typed page unread; the reply is then told
    the page was not read, never to quote it."""
    from src.application.services.agent_loop import UNREAD_NOTE

    _, registry, executed = registry_for(
        outcomes={"web.fetch": [SimpleNamespace(text="A 10")]}
    )
    inference = Scripted(
        [call("web.fetch", {"url": "https://a.vn/p"}), answer("A là 10.")]
    )
    result = await AgentLoop(inference, registry, decision_only=True).run(
        user("Đọc https://a.vn/p, còn https://b.vn/p thì thôi")
    )
    assert [args.get("url") for name, args in executed if name == "web.fetch"] == [
        "https://a.vn/p"
    ]
    note = UNREAD_NOTE.format(urls="https://b.vn/p")
    assert result.observations[-1].text.endswith(note)
    final = harness_routes.agent_answer_options({}, result)
    assert final["evidence"][0].decode().endswith(note)
