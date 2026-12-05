"""Sweep 2026-12-05 fixes in the O2 loop, reproduced with a real AgentLoop and fake inference.

- 0: six executed steps (three typed pages, three requested files) ended in
  agent_budget_exhausted although answering was the only move left.
- 1: a refused first fetch left only web.fetch offered, dropping web.search and the
  requested creation tools step 0 had offered.
- 2: a refused variant of a typed URL ("https://b.vn/p/") counted the typed page as tried,
  so it was never fetched and UNREAD_NOTE left it out.
- 3: "hay" (= good), "rather" or "if it" anywhere in a two-file request read as file
  alternatives, so the second file was dropped without UNMADE_NOTE.
- 4: a failed web.fetch after a completed web.search sent the planner UNSOURCED_NOTE,
  telling it to drop the figures the search had found.
"""

import asyncio
from types import SimpleNamespace

import pytest

from apps.harness import routes as harness_routes
from src.application.services.agent_loop import (
    UNREAD_NOTE,
    AgentError,
    AgentLoop,
    alternative_files,
    data_read,
    latest_owner_urls,
    next_catalog,
    page_key,
    unread_owner_urls,
)
from src.application.services.tool_registry import UNSOURCED_NOTE
from tests.test_agent_create_tools import READ_TOOLS, Scripted, answer, call, names
from tests.test_agent_round13 import (
    CSV,
    DOCX,
    XLSX,
    catalog_with,
    error,
    fetch,
    registry_for,
    unmade,
    user,
)

THREE_PAGES = (
    "Đọc https://a.vn/1, https://b.vn/2 và https://c.vn/3 rồi tạo một báo cáo Word, "
    "một file Excel và một file CSV tổng hợp"
)


def six_steps():
    return [
        call("web.fetch", {"url": "https://a.vn/1"}),
        call("web.fetch", {"url": "https://b.vn/2"}),
        call("web.fetch", {"url": "https://c.vn/3"}),
        call(DOCX, {"request": "Báo cáo tổng hợp A 1, B 2, C 3"}),
        call(XLSX, {"request": "Bảng số liệu A 1, B 2, C 3"}),
        call(CSV, {"request": "CSV số liệu A 1, B 2, C 3"}),
    ]


def pages():
    return {
        "web.fetch": [
            SimpleNamespace(text=f"{name} {n}")
            for n, name in ((1, "A"), (2, "B"), (3, "C"))
        ]
    }


# --- finding 0: a spent step budget after executed steps ends in the answer -----------------


@pytest.mark.asyncio
async def test_six_executed_steps_end_in_an_answer_decision():
    """Finding 0: the turn raised agent_budget_exhausted with all three files stored."""
    _, registry, executed = registry_for(DOCX, XLSX, CSV, outcomes=pages())
    # Only six decisions are scripted: a seventh model call would fail the test.
    inference = Scripted(six_steps())
    result = await AgentLoop(inference, registry, decision_only=True).run(
        user(THREE_PAGES)
    )
    assert inference.catalogs[3:] == [[DOCX, XLSX, CSV], [XLSX, CSV], [CSV]]
    assert [name for name, _ in executed] == [
        "web.fetch",
        "web.fetch",
        "web.fetch",
        DOCX,
        XLSX,
        CSV,
    ]
    assert (result.answer, result.decision) == ("", "answer")
    assert [row["name"] for row in result.artifacts] == [
        "docx.out",
        "xlsx.out",
        "csv.out",
    ]
    assert all(step["state"] == "completed" for step in result.steps)
    assert all("[Host note" not in item.text for item in result.observations)
    # The reply is written from the loop's results, the latest one first.
    final = harness_routes.agent_answer_options({}, result)
    assert final["evidence"][0].decode().endswith(result.observations[-1].text)


@pytest.mark.asyncio
async def test_a_spent_budget_still_names_the_file_not_made():
    """The notes the answer path adds are added when the budget ends the loop too."""
    _, registry, _ = registry_for(
        DOCX, XLSX, outcomes={"web.search": [SimpleNamespace(text="[S1] x", urls=())]}
    )
    inference = Scripted(
        [call("web.search", {"query": "doanh thu"}), call(DOCX, {"request": "Báo cáo"})]
    )
    result = await AgentLoop(inference, registry, max_steps=2, decision_only=True).run(
        user("Tìm doanh thu rồi tạo một file Word báo cáo và một file Excel số liệu")
    )
    assert result.decision == "answer"
    assert result.observations[-1].text.endswith(unmade(XLSX))


@pytest.mark.asyncio
async def test_a_last_failed_step_after_a_completed_one_ends_in_an_answer():
    """Boundary: a failed last step still ran; the reply reads its failure result."""
    _, registry, _ = registry_for(
        outcomes={
            "web.search": [
                SimpleNamespace(text="[S1] x", urls=("https://x.vn/a",)),
            ],
            "web.fetch": [error("web_fetch_timeout")],
        }
    )
    inference = Scripted(
        [
            call("web.search", {"query": "giá"}),
            call("web.fetch", {"url": "https://x.vn/a"}),
        ]
    )
    result = await AgentLoop(inference, registry, max_steps=2, decision_only=True).run(
        user("Tìm giá vàng")
    )
    assert result.decision == "answer"
    assert [step["state"] for step in result.steps] == ["completed", "failed"]


@pytest.mark.asyncio
async def test_a_cancel_during_the_last_step_is_reported_as_cancelled():
    """Negative: a cancelled turn never turns into an answer decision."""
    cancel = asyncio.Event()

    async def search(name, args):
        cancel.set()
        return SimpleNamespace(text="[S1] x", urls=())

    _, registry, _ = registry_for(outcomes={})
    registry.execute = search
    with pytest.raises(AgentError) as caught:
        await AgentLoop(
            Scripted([call("web.search", {"query": "giá"})]),
            registry,
            max_steps=1,
            decision_only=True,
        ).run(user("Tìm giá vàng"), cancel=cancel)
    assert caught.value.code == "agent_cancelled"


@pytest.mark.asyncio
async def test_a_budget_ending_on_a_rejection_stays_exhausted():
    """Negative: a loop whose last step was refused is stuck, not finished."""
    _, registry, _ = registry_for(
        outcomes={"web.search": [SimpleNamespace(text="[S1] x", urls=())]}
    )
    inference = Scripted(
        [
            call("web.search", {"query": "giá"}),
            call("web.fetch", {"url": "https://invented.example/x"}),
        ]
    )
    with pytest.raises(AgentError) as caught:
        await AgentLoop(inference, registry, max_steps=2, decision_only=True).run(
            user("Tìm giá vàng")
        )
    assert caught.value.code == "agent_budget_exhausted"


@pytest.mark.asyncio
async def test_a_budget_with_no_completed_step_stays_exhausted():
    """Negative: only failures ran, so nothing grounds an answer."""
    _, registry, _ = registry_for(
        outcomes={"web.search": [error("search_rate_limited"), error("search_down")]}
    )
    inference = Scripted(
        [call("web.search", {"query": "giá"}), call("web.search", {"query": "giá 2"})]
    )
    with pytest.raises(AgentError) as caught:
        await AgentLoop(inference, registry, max_steps=2, decision_only=True).run(
            user("Tìm giá vàng")
        )
    assert caught.value.code == "agent_budget_exhausted"


@pytest.mark.asyncio
async def test_a_loop_that_writes_its_own_answer_keeps_the_budget_failure():
    """Negative: without decision_only nobody writes the reply afterwards (TPE-2 contract)."""
    _, registry, _ = registry_for(DOCX, XLSX, CSV, outcomes=pages())
    with pytest.raises(AgentError) as caught:
        await AgentLoop(Scripted(six_steps()), registry).run(user(THREE_PAGES))
    assert caught.value.code == "agent_budget_exhausted"


# --- finding 1: a refused first step keeps the first step's catalog -------------------------


@pytest.mark.asyncio
async def test_a_refused_first_fetch_still_searches_and_creates_the_file():
    """Finding 1: step 1 offered only ["web.fetch"], so the file could never be created."""
    tools, registry, executed = registry_for(
        XLSX,
        outcomes={
            "web.search": [
                SimpleNamespace(
                    text="[S1] SJC 84.500.000", urls=("https://sjc.com.vn/gia",)
                )
            ]
        },
    )
    inference = Scripted(
        [
            call("web.fetch", {"url": "https://sjc.com.vn/gia-vang-hom-nay"}),
            call("web.search", {"query": "giá vàng SJC hôm nay"}),
            call(XLSX, {"request": "Bảng giá vàng SJC 84.500.000"}),
            answer("Đã tạo."),
        ]
    )
    result = await AgentLoop(inference, registry, decision_only=True).run(
        user("Tìm giá vàng SJC hôm nay rồi tạo file Excel")
    )
    assert inference.catalogs[1] == inference.catalogs[0] == READ_TOOLS + [XLSX]
    # The invented URL never reached the fetcher.
    assert [name for name, _ in executed] == ["web.search", XLSX]
    assert result.steps[0]["code"] == "fetch_url_untrusted"
    assert [row["name"] for row in result.artifacts] == ["xlsx.out"]
    assert not tools.calls[0][1].argument.endswith(UNSOURCED_NOTE)


def test_a_second_refused_first_fetch_spends_only_web_fetch():
    """Boundary: two refusals spend web.fetch; search and the file stay offered."""
    history = [
        fetch("https://a.example/x", "rejected", "fetch_url_untrusted"),
        fetch("https://b.example/y", "rejected", "fetch_url_untrusted"),
    ]
    offered = names(next_catalog(catalog_with(XLSX), history))
    assert "web.fetch" not in offered
    assert offered == [name for name in READ_TOOLS if name != "web.fetch"] + [XLSX]


def test_a_refused_first_fetch_unlocks_nothing_beyond_the_first_catalog():
    """Negative: a reads-only catalog never gains a creation tool from a refusal."""
    history = [fetch("https://a.example/x", "rejected", "fetch_url_untrusted")]
    assert names(next_catalog(catalog_with(), history)) == READ_TOOLS


# --- finding 2: a refused variant of a typed URL leaves the page unread ---------------------

TWO_PAGES = "So sánh nội dung https://a.vn/p và https://b.vn/p giúp mình"


@pytest.mark.parametrize(
    "variant", ["https://b.vn/p/", "https://www.b.vn/p", "https://b.vn/p."]
)
def test_a_refused_variant_does_not_count_the_typed_page_as_tried(variant):
    owner = latest_owner_urls(user(TWO_PAGES))
    refused = [fetch(variant, "rejected", "fetch_url_untrusted")]
    assert unread_owner_urls(owner, refused) == {
        page_key("https://a.vn/p"),
        page_key("https://b.vn/p"),
    }
    # Boundary: a fetch that ran, read or failed, tried the page.
    for state in ("completed", "failed"):
        assert unread_owner_urls(owner, [fetch(variant, state)]) == {
            page_key("https://a.vn/p")
        }


@pytest.mark.asyncio
async def test_a_refused_variant_of_a_typed_url_is_fetched_afterwards():
    """Finding 2: catalogs were [full, [web.fetch], []] and b.vn was never read."""
    _, registry, executed = registry_for(
        outcomes={
            "web.fetch": [SimpleNamespace(text="A 10"), SimpleNamespace(text="B 12")]
        }
    )
    inference = Scripted(
        [
            call("web.fetch", {"url": "https://b.vn/p/"}),
            call("web.fetch", {"url": "https://a.vn/p"}),
            call("web.fetch", {"url": "https://b.vn/p"}),
            answer("A 10, B 12."),
        ]
    )
    result = await AgentLoop(inference, registry, decision_only=True).run(
        user(TWO_PAGES)
    )
    assert inference.catalogs[2] == ["web.fetch"]
    assert [args["url"] for _, args in executed] == ["https://a.vn/p", "https://b.vn/p"]
    assert result.steps[0]["code"] == "fetch_url_untrusted"
    assert "[Host note" not in result.observations[-1].text


@pytest.mark.asyncio
async def test_a_refused_variant_left_unread_reaches_the_reply_as_unread():
    """Finding 2: when the model answers after the other page, the reply learns b.vn
    was not read instead of nothing."""
    _, registry, _ = registry_for(
        outcomes={"web.fetch": [SimpleNamespace(text="A 10")]}
    )
    inference = Scripted(
        [
            call("web.fetch", {"url": "https://b.vn/p/"}),
            call("web.fetch", {"url": "https://a.vn/p"}),
            answer("A là 10."),
        ]
    )
    result = await AgentLoop(inference, registry, decision_only=True).run(
        user(TWO_PAGES)
    )
    note = UNREAD_NOTE.format(urls="https://b.vn/p")
    assert result.observations[-1].text.endswith(note)


# --- finding 3: only a connective between two file kinds makes them alternatives ------------

GOOD_WORDS = [
    "Tạo một báo cáo Word và một bảng Excel về 10 cuốn sách hay nhất năm 2025",
    "Tạo file Word giới thiệu và file Excel danh sách các quán cà phê hay ở Đà Lạt",
    "Tạo file Word về những cuốn sách hay và file Excel danh sách",
    "Tạo file Word giới thiệu phim hay, file Excel lịch chiếu",
    "Tạo file Word liệt kê 5 hoặc 6 cuốn sách, file Excel số liệu",
    "Tạo file Word và Excel cho 2 hoặc 3 sản phẩm",
    "Create a Word report and an Excel sheet comparing laptops, rather detailed please",
    "Create a Word summary and a CSV of sales; if it helps, include totals",
]


@pytest.mark.parametrize("text", GOOD_WORDS)
def test_ordinary_words_are_not_file_alternatives(text):
    assert not alternative_files(user(text))


@pytest.mark.parametrize(
    "text",
    [
        "Tạo file Excel hay là CSV bảng giá vàng",
        "Tạo file Excel, CSV cũng được",
        "Give me an Excel file rather than a CSV",
        "Excel preferred, otherwise CSV",
        "Tạo bảng tính Excel (xlsx) hoặc file CSV",
        "Create a CSV instead of an Excel file",
    ],
)
def test_connectives_between_kinds_stay_alternatives(text):
    """Boundary: the measured alternatives (test_agent_round13.ALTERNATIVES) and these stay."""
    assert alternative_files(user(text))


@pytest.mark.asyncio
async def test_a_word_and_excel_request_about_good_books_creates_both_files():
    """Finding 3 through the loop: the Excel tool was dropped after the Word step."""
    _, registry, _ = registry_for(DOCX, XLSX, outcomes={})
    inference = Scripted(
        [
            call(DOCX, {"request": "Báo cáo 10 cuốn sách hay nhất năm 2025"}),
            call(XLSX, {"request": "Bảng 10 cuốn sách hay nhất năm 2025"}),
            answer("Đã tạo hai tệp."),
        ]
    )
    result = await AgentLoop(inference, registry, decision_only=True).run(
        user(GOOD_WORDS[0])
    )
    assert inference.catalogs[1] == [XLSX]
    assert [row["name"] for row in result.artifacts] == ["docx.out", "xlsx.out"]


@pytest.mark.asyncio
async def test_an_unmade_second_file_after_good_words_is_named():
    """Finding 3: the reply was never told the Excel file was not made."""
    _, registry, _ = registry_for(DOCX, XLSX, outcomes={})
    inference = Scripted([call(DOCX, {"request": "Báo cáo"}), answer("Xong.")])
    result = await AgentLoop(inference, registry, decision_only=True).run(
        user(GOOD_WORDS[1])
    )
    assert result.observations[0].text.endswith(unmade(XLSX))


# --- finding 4: a completed read keeps its data after a later read fails --------------------


async def create_after(
    outcomes, steps, text="Tìm giá vàng SJC hôm nay rồi tạo file Excel bảng giá"
):
    tools, registry, executed = registry_for(XLSX, outcomes=outcomes)
    inference = Scripted(
        [
            *steps,
            call(XLSX, {"request": "Bảng giá vàng SJC: mua 84.500.000"}),
            answer("Đã tạo."),
        ]
    )
    result = await AgentLoop(inference, registry, decision_only=True).run(user(text))
    assert [row["name"] for row in result.artifacts] == ["xlsx.out"]
    return tools.calls[0][1].argument, executed


@pytest.mark.asyncio
async def test_a_failed_fetch_after_a_completed_search_keeps_the_search_figures():
    """Finding 4: UNSOURCED_NOTE told the planner to leave the found prices empty."""
    hit = "https://shop.example/gia-vang"
    request, executed = await create_after(
        {
            "web.search": [
                SimpleNamespace(text=f"[S1] SJC mua 84.500.000 {hit}", urls=(hit,))
            ],
            "web.fetch": [error("web_fetch_text_limit")],
        },
        [
            call("web.search", {"query": "giá vàng SJC hôm nay"}),
            call("web.fetch", {"url": hit}),
        ],
    )
    assert [name for name, _ in executed] == ["web.search", "web.fetch", XLSX]
    assert UNSOURCED_NOTE not in request


@pytest.mark.asyncio
async def test_a_failed_search_alone_keeps_the_unsourced_note():
    """Negative: no read of the turn completed, so the planner is still told."""
    request, _ = await create_after(
        {"web.search": [error("web_search_provider_unavailable")]},
        [call("web.search", {"query": "giá vàng SJC hôm nay"})],
    )
    assert request.endswith(UNSOURCED_NOTE)


@pytest.mark.asyncio
async def test_two_failed_reads_keep_the_unsourced_note():
    """Boundary: a failed search, then a failed fetch of the typed page: nothing completed."""
    url = "https://sjc.com.vn/gia-vang"
    request, executed = await create_after(
        {
            "web.search": [error("web_search_provider_unavailable")],
            "web.fetch": [error("web_fetch_timeout")],
        },
        [
            call("web.search", {"query": "giá vàng SJC hôm nay"}),
            call("web.fetch", {"url": url}),
        ],
        text=f"Đọc {url} rồi tạo file Excel bảng giá",
    )
    assert [name for name, _ in executed] == ["web.search", "web.fetch", XLSX]
    assert request.endswith(UNSOURCED_NOTE)


def test_data_read_counts_only_completed_source_reads():
    assert data_read([{"tool": "web.search", "state": "completed"}])
    assert data_read([fetch("https://a.vn/p")])
    assert not data_read([{"tool": "web.search", "state": "failed"}])
    assert not data_read([fetch("https://a.vn/p", "rejected", "fetch_url_untrusted")])
    assert not data_read([{"tool": "time.now", "state": "completed"}])
    assert not data_read([{"tool": "calc", "state": "completed"}])
    assert not data_read([{"tool": XLSX, "state": "completed"}])
    assert not data_read([])


def test_a_failed_fetch_after_a_completed_search_keeps_the_figures_in_the_decision_rule():
    """The decision step keeps earlier completed read data after a later read failed (sweep [4])."""
    from apps.harness.inference import (
        CREATE_AFTER_FAILURE_RULE,
        CREATE_AFTER_PARTIAL_FAILURE_RULE,
        build_action_request,
    )
    from src.application.services.agent_loop import next_catalog
    from tests.test_agent_create_tools import entries

    message = [{"role": "user", "content": "Làm bảng tính Excel so sánh giá"}]
    mixed = [
        {"tool": "web.search", "state": "completed"},
        {"tool": "web.fetch", "state": "failed", "code": "x"},
    ]
    content, _, _ = build_action_request(
        message,
        catalog=next_catalog(entries(), mixed),
        action_history=mixed,
    )
    text = content[-1]["content"]
    assert CREATE_AFTER_PARTIAL_FAILURE_RULE in text
    assert CREATE_AFTER_FAILURE_RULE not in text
    failed = [{"tool": "web.search", "state": "failed", "code": "x"}]
    content, _, _ = build_action_request(
        message,
        catalog=next_catalog(entries(), failed),
        action_history=failed,
    )
    text = content[-1]["content"]
    assert CREATE_AFTER_FAILURE_RULE in text
    assert CREATE_AFTER_PARTIAL_FAILURE_RULE not in text


def _answers(schema):
    return any(
        "call" not in variant.get("properties", {})
        for variant in schema["properties"]["action"]["anyOf"]
    )


def test_the_next_requested_file_step_must_call_its_create_tool():
    """Live 2026-12-05: with only file.create_csv left, CORE answered without the CSV file."""
    from apps.harness.inference import build_action_request

    catalog = [
        {"name": "file.create_csv", "effect": "A", "args": {"type": "object"}},
    ]
    history = [
        {"tool": "web.fetch", "state": "completed"},
        {"tool": "doc.create_docx", "state": "completed"},
        {"tool": "sheet.create_xlsx", "state": "completed"},
    ]
    words = "Đọc trang rồi tạo một báo cáo Word, một file Excel và một file CSV"
    _, schema, _ = build_action_request(
        [{"role": "user", "content": words}], catalog=catalog, action_history=history
    )
    assert not _answers(schema)
    # Kinds offered as alternatives ask for one file: the answer stays possible.
    _, schema, _ = build_action_request(
        [{"role": "user", "content": "Tạo file Excel hoặc CSV về chi tiêu"}],
        catalog=catalog,
        action_history=[{"tool": "sheet.create_xlsx", "state": "completed"}],
    )
    assert _answers(schema)
    # Before any creation step (reads only) the answer also stays possible.
    _, schema, _ = build_action_request(
        [{"role": "user", "content": words}],
        catalog=catalog,
        action_history=[{"tool": "web.search", "state": "completed"}],
    )
    assert _answers(schema)


def test_the_next_file_is_forced_only_when_the_user_joined_the_kinds():
    """Post-sweep review: a short yes to an offer and fallback wordings keep the answer."""
    from apps.harness.inference import build_action_request

    catalog = [{"name": "file.create_csv", "effect": "A", "args": {"type": "object"}}]
    history = [{"tool": "doc.create_docx", "state": "completed"}]
    for words in (
        "ừ, làm đi",
        "Tạo file Word, nếu không được thì CSV cũng được",
        "Make a Word file, and if that fails a CSV",
    ):
        _, schema, _ = build_action_request(
            [{"role": "user", "content": words}],
            catalog=catalog,
            action_history=history,
        )
        assert _answers(schema), words
    _, schema, _ = build_action_request(
        [{"role": "user", "content": "Tạo một file Word và một file CSV về chi tiêu"}],
        catalog=catalog,
        action_history=history,
    )
    assert not _answers(schema)


@pytest.mark.parametrize(
    "words",
    [
        "Tìm giá vàng hôm nay, nếu giá trên 80 triệu thì tạo file Excel",
        "Search the gold price; if it rose, create an Excel file, otherwise just tell me",
        "Tìm giá vàng, có thể tạo file Excel nếu bạn thấy cần",
        "Tìm giá vàng rồi cho mình biết có nên tạo file Excel không?",
        "Tìm xem tạo file Excel bằng Python thế nào",
        "Tìm giá vàng. Hôm qua bạn đã tạo file Excel rồi, giờ chỉ cần trả lời",
        "Search the gold price and tell me; I'll create an Excel file later",
        "Tìm giá vàng rồi tạo file Excel khi mình xác nhận",
        "Tạo một file Word giới thiệu 3 cuốn sách hay về lịch sử Việt Nam",
    ],
)
def test_after_the_reads_the_model_still_decides_whether_to_create(words):
    """Review 2026-12-05 of 21fbc52 (reverted): forcing the create call after the reads made
    conditional, optional, deferred and question-style mentions write a file. Creation
    intent only narrows the catalog (ADR-203); an answer without the file is reported by
    note_creation_unmade instead."""
    from apps.harness.inference import build_action_request
    from src.application.services.agent_loop import next_catalog
    from src.application.services.creation_intent import creation_intent

    kinds = sorted(creation_intent(words))
    entries = [
        {"name": "web.search", "effect": "R", "args": {"type": "object"}},
        {"name": "web.fetch", "effect": "R", "args": {"type": "object"}},
    ] + [{"name": kind, "effect": "A", "args": {"type": "object"}} for kind in kinds]
    history = [
        {"tool": "web.search", "state": "completed"},
        {"tool": "web.fetch", "state": "completed", "args": {"url": "https://a.vn/x"}},
    ]
    catalog = list(next_catalog(entries, history))
    _, schema, _ = build_action_request(
        [{"role": "user", "content": words}], catalog=catalog, action_history=history
    )
    assert _answers(schema)
