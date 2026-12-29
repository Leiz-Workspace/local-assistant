"""The host compares a created file's person names with the turn's sources (owner 2026-12-05).

Live 2026-12-05: a "sách hay" workbook paired books found by web.search with authors the
model remembered ("Bí mật hậu cung" – Nguyễn Huy Tưởng); no search result named them. A
name of the file that neither the turn's source text nor the user's words contain is now
marked "(cần kiểm tra)" in the file and reported in the creation observation.
"""

from dataclasses import replace
from types import SimpleNamespace
from uuid import uuid4

import pytest

from apps.harness import document_tools
from apps.harness.document_tools import UNSOURCED_MARK, check_sources, creation_text
from src.application.services.agent_loop import AgentLoop, turn_sources
from src.application.services.office_plan_contract import (
    content_texts,
    formula_texts,
    map_content,
    validate_plan,
)
from src.application.services.source_check import (
    folded,
    mark_names,
    person_names,
    unsourced_names,
)
from src.application.services.tool_registry import CREATE_TOOLS
from tests.test_agent_create_tools import (
    ALL_ON,
    ReadyTools,
    Scripted,
    answer,
    call,
    full_registry,
)

SOURCES = (
    "[S1] Danh tướng triều Trần - Tác giả: Đại tá, nhà văn Phùng Văn Khai\n"
    "URL: https://vansudia.net/a\n"
    "[S2] Việt Sử Yếu\nURL: https://hoctot.vn/viet-su-yeu-hoang-cao-khai\n"
    "Cuốn Việt Sử Yếu là tác phẩm quan trọng.",
)
BOOKS = {
    "title": "Sách lịch sử",
    "sheets": [
        {
            "name": "Sách",
            "rows": [
                ["Tên sách", "Tác giả"],
                ["Danh tướng triều Trần", "Phùng Văn Khai"],
                ["Việt Sử Yếu", "Hoàng Cao Khải"],
                ["Bí mật hậu cung", "Nguyễn Huy Tưởng"],
                ["Cẩm tú cầu", {"value": "Nguyễn Huy Tưởng"}],
            ],
        }
    ],
}


def test_person_names_need_a_surname_and_three_or_four_capitalized_words():
    text = (
        "Tác giả Nguyễn Huy Tưởng viết. Lịch Sử Việt Nam Bằng Tranh của Trần Bạch Đằng; "
        "đơn mẫu của Nguyễn Văn A, Lê Lợi, Ngô Sĩ Liên, Ông Nguyễn Văn Ba và Hồ Xuân Hương."
    )
    assert person_names(text) == [
        "Nguyễn Huy Tưởng",
        "Trần Bạch Đằng",
        "Ngô Sĩ Liên",
        "Nguyễn Văn Ba",
        "Hồ Xuân Hương",
    ]
    assert person_names("Tên Sách | Tác Giả | Ghi Chú") == []


@pytest.mark.parametrize(
    "text",
    [
        "Mã Sản Phẩm",
        "Lương Cơ Bản",
        "Phí Vận Chuyển",
        "Phạm Vi Áp Dụng",
        "Lưu Ý Quan Trọng",
        "Lý Do Chọn Đề Tài",
        "Tăng Trưởng Kinh Tế",
        "Tiêu Chí Đánh Giá",
        "Đào Tạo Nhân Lực",
        "Thái Bình Dương",
        "Hồ Hoàn Kiếm",
        "Vương Quốc Anh",
        "Hà Nội Băm Sáu Phố Phường",
        "Hoàng Gia Anh",
        "Châu Mỹ La Tinh",
        "Hoàng Thành Thăng Long",
        "Phan Rang Tháp Chàm",
        "Vũ Trụ Bao La",
        "Nguyễn Huy Tưởng Và Những Người Bạn Văn",
        "Phan Xi Păng",
        "Hoàng Liên Sơn",
        "Hoàng Sa Trường Sa",
        "Vũ Hán Trung Quốc",
        "Phạm Trù Triết Học",
        "Võ Lâm Truyền Kỳ",
        "Cao Nguyên Lâm Viên",
    ],
)
def test_capitalized_headers_titles_and_places_are_not_names(text):
    # Review 2026-12-05: surnames that are also common words made these "names".
    assert person_names(text) == []


def test_a_name_in_a_url_slug_or_without_diacritics_counts_as_sourced():
    assert folded("Hoàng Cao Khải") == "hoang cao khai"
    assert (
        unsourced_names(["Hoàng Cao Khải"], "https://x.vn/viet-su-yeu-hoang-cao-khai")
        == []
    )
    assert unsourced_names(["Đặng Thùy Trâm"], "nhat ky dang thuy tram") == []
    assert unsourced_names(["Lê Văn Hưu"], "Lê Văn Hưu Tiến") == []
    assert unsourced_names(["Lê Văn Hưu"], "Lê Văn Hưuu") == ["Lê Văn Hưu"]


def test_map_content_touches_every_visible_text_but_formulas_titles_and_code():
    plan = {
        "title": "Nguyễn Huy Tưởng",
        "blocks": [
            {"type": "heading", "level": 1, "text": "Nguyễn Huy Tưởng"},
            {"type": "paragraph", "text": "Viết bởi Nguyễn Huy Tưởng."},
            {"type": "list", "items": ["Nguyễn Huy Tưởng"]},
            {
                "type": "table",
                "header": ["Nguyễn Huy Tưởng"],
                "rows": [["Nguyễn Huy Tưởng"]],
            },
            {"type": "code", "text": "Nguyễn Huy Tưởng"},
        ],
    }
    changed = map_content("docx", plan, lambda text: text.upper())
    assert changed["title"] == plan["title"]
    assert changed["blocks"][0]["text"] == "NGUYỄN HUY TƯỞNG"
    assert changed["blocks"][1]["text"] == "VIẾT BỞI NGUYỄN HUY TƯỞNG."
    assert changed["blocks"][3]["header"] == ["NGUYỄN HUY TƯỞNG"]
    assert changed["blocks"][4]["text"] == "Nguyễn Huy Tưởng"
    assert plan["blocks"][1]["text"] == "Viết bởi Nguyễn Huy Tưởng."
    assert len(content_texts("docx", plan)) == 5
    rows = [["Tên"], ["=A1"], [{"formula": "B1"}], [{"value": "=C1"}], ["x"]]
    sheet = {"sheets": [{"name": "A", "rows": rows}]}
    assert content_texts("xlsx", sheet) == ["Tên", "x"]
    assert formula_texts(sheet) == ["=A1", "B1", "=C1"]
    assert content_texts("csv", {"rows": [["a", 1]], "header": ["h"]}) == ["h", "a"]


def asked_registry(tools, name, **options):
    """A registry whose message asks for this one file, so the loop does not ask for more."""
    creation = replace(ALL_ON, requested=frozenset({name}))
    return full_registry(tools, creation=creation, **options)


def creation_call(sources, user="Tạo file Excel 3 cuốn sách lịch sử và tác giả"):
    """A creation call as the registry builds it: earlier turns plus an empty last turn.

    The current request is not in ``messages`` (routes.py passes ``messages[:-1]``); the
    agent loop adds the owner's words to the turn's sources instead.
    """
    if sources is not None:
        sources = tuple(sources) + (user,)
    return SimpleNamespace(
        identifier=uuid4(),
        sources=sources,
        messages=({"role": "user", "content": ""},),
    )


def test_unsourced_authors_are_marked_in_the_file():
    plan = validate_plan("xlsx", BOOKS)
    decoded, checked, (names, marked) = check_sources(
        creation_call(SOURCES), "xlsx", BOOKS, plan, []
    )
    assert names == ["Nguyễn Huy Tưởng"] and marked
    rows = checked["sheets"][0]["rows"]
    values = [row[1]["value"] if isinstance(row[1], dict) else row[1] for row in rows]
    assert "Phùng Văn Khai" in str(values) and UNSOURCED_MARK not in str(values[:3])
    assert str(values).count("Nguyễn Huy Tưởng" + UNSOURCED_MARK) == 2
    assert decoded["sheets"][0]["rows"][4][1]["value"].endswith(UNSOURCED_MARK)
    assert BOOKS["sheets"][0]["rows"][3][1] == "Nguyễn Huy Tưởng"


def test_a_name_the_user_gave_or_the_planner_marked_is_left_alone():
    plan = validate_plan("xlsx", BOOKS)
    user = "Thêm Nguyễn Huy Tưởng vào danh sách"
    _, _, (names, _) = check_sources(
        creation_call(SOURCES, user), "xlsx", BOOKS, plan, []
    )
    assert not names
    already = {
        "title": "x",
        "blocks": [{"type": "paragraph", "text": "Nguyễn Huy Tưởng (cần kiểm tra)."}],
    }
    decoded, _, (names, marked) = check_sources(
        creation_call(SOURCES), "docx", already, validate_plan("docx", already), []
    )
    assert names == ["Nguyễn Huy Tưởng"] and marked
    assert decoded["blocks"][0]["text"] == "Nguyễn Huy Tưởng (cần kiểm tra)."


@pytest.mark.parametrize("sources", [None])
def test_a_turn_without_reads_or_a_slash_command_is_not_checked(sources):
    plan = validate_plan("xlsx", BOOKS)
    decoded, checked, result = check_sources(
        creation_call(sources), "xlsx", BOOKS, plan, []
    )
    assert decoded is BOOKS and checked is plan and result == ((), ())


def test_a_failed_read_leaves_every_name_unsourced():
    plan = validate_plan("xlsx", BOOKS)
    _, _, (names, _) = check_sources(creation_call(()), "xlsx", BOOKS, plan, [])
    assert names == ["Phùng Văn Khai", "Hoàng Cao Khải", "Nguyễn Huy Tưởng"]


def test_a_mark_that_would_break_a_limit_keeps_the_plan_and_still_reports(monkeypatch):
    plan = validate_plan("xlsx", BOOKS)
    monkeypatch.setattr(document_tools, "UNSOURCED_MARK", "x" * 5000)
    decoded, checked, (names, marked) = check_sources(
        creation_call(SOURCES), "xlsx", BOOKS, plan, []
    )
    assert decoded is BOOKS and checked is plan
    assert names == ["Nguyễn Huy Tưởng"] and not marked


def test_the_observation_names_the_unsourced_people():
    plan = validate_plan("xlsx", BOOKS)
    row = {
        "id": str(uuid4()),
        "name": "sach.xlsx",
        "media_type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "size": 10,
        "sha256": "0" * 64,
    }
    names = (["Nguyễn Huy Tưởng", "Trần Văn Hùng"], ("Nguyễn Huy Tưởng",))
    text, result, _ = creation_text("xlsx", row, plan, names)
    assert "Nguyễn Huy Tưởng; Trần Văn Hùng" in text
    assert "'(cần kiểm tra)' sau 1 tên" in text
    assert result["unsourced_names"] == 2 and result["unsourced_marked"] == 1
    text, result, _ = creation_text("xlsx", row, plan, (["Trần Văn Hùng"], ()))
    assert "Trần Văn Hùng" in text and "'(cần kiểm tra)' sau" not in text
    plain, result, _ = creation_text("xlsx", row, plan)
    assert "Host đối chiếu" not in plain and "unsourced_names" not in result


def test_turn_sources_keeps_completed_read_text_only():
    history = [
        {"tool": "time.now", "state": "completed", "observation": "giờ"},
        {"tool": "web.search", "state": "completed", "observation": "S1"},
        {"tool": "web.fetch", "state": "failed", "observation": "Tool failed."},
        {"tool": "web.fetch", "state": "rejected", "observation": "refused"},
    ]
    assert turn_sources(history) == ("S1",)
    assert turn_sources(history, "lời người dùng") == ("S1", "lời người dùng")
    assert turn_sources(history[:1], "lời người dùng") is None
    assert turn_sources([history[2]]) == ()


def test_the_model_own_query_and_an_empty_search_are_not_sources():
    # Review 2026-12-05: "truy vấn: sách Nguyễn Huy Tưởng" made the remembered name sourced.
    query = (
        "[UNTRUSTED TOOL RESULT]\nKết quả tìm kiếm web host chạy qua /search (SearXNG), "
        "truy vấn: sách Nguyễn Huy Tưởng\nĐây là đoạn trích.\n\n[S1] Bí mật hậu cung\n"
        "URL: https://x.vn/a\nTiểu thuyết cung đình."
    )
    kb = "Đoạn trích host tìm qua /kb trong các tệp, truy vấn: Nguyễn Huy Tưởng\nK1"
    history = [
        {"tool": "web.search", "state": "completed", "observation": query},
        {"tool": "knowledge.search", "state": "completed", "observation": kb},
        {
            "tool": "web.search",
            "state": "completed",
            "observation": "Nguyễn Huy Tưởng",
            "empty": True,
        },
    ]
    sources = turn_sources(history)
    assert len(sources) == 2 and "Bí mật hậu cung" in sources[0]
    assert unsourced_names(["Nguyễn Huy Tưởng"], "\n".join(sources)) == [
        "Nguyễn Huy Tưởng"
    ]


def test_a_mark_never_lands_inside_a_longer_name():
    # Review 2026-12-05: "Nguyễn Văn An (cần kiểm tra)h" broke a sourced name.
    mark = UNSOURCED_MARK
    text = "Nguyễn Văn Anh và Nguyễn Văn An."
    assert (
        mark_names(text, ["Nguyễn Văn An"], mark)
        == f"Nguyễn Văn Anh và Nguyễn Văn An{mark}."
    )
    text = "Trần Văn Nam Anh và Trần Văn Nam"
    assert mark_names(text, ["Trần Văn Nam Anh", "Trần Văn Nam"], mark) == (
        f"Trần Văn Nam Anh{mark} và Trần Văn Nam{mark}"
    )
    assert mark_names("Trần Lê Văn Tám", ["Lê Văn Tám"], mark) == "Trần Lê Văn Tám"
    assert mark_names("không có tên", ["Lê Văn Tám"], mark) == "không có tên"


def test_every_copy_is_marked_headers_and_headings_included():
    # Review round 2: a header row, a sheet without a "header" key and a heading held
    # remembered authors that were neither marked nor reported.
    sheet = {
        "title": "Bảng",
        "sheets": [
            {"name": "A", "rows": [["Bí mật hậu cung", "Nguyễn Văn Bình"]]},
            {
                "name": "B",
                "header": True,
                "rows": [["Tháng", "Nguyễn Văn Bình"], ["1", "Nguyễn Văn Bình"]],
            },
        ],
    }
    decoded, _, (names, marked) = check_sources(
        creation_call(SOURCES), "xlsx", sheet, validate_plan("xlsx", sheet), []
    )
    assert names == ["Nguyễn Văn Bình"] and marked
    cells = [row[1] for item in decoded["sheets"] for row in item["rows"]]
    assert cells == ["Nguyễn Văn Bình" + UNSOURCED_MARK] * 3
    doc = {
        "title": "x",
        "blocks": [
            {
                "type": "heading",
                "level": 2,
                "text": "Bí mật hậu cung - Nguyễn Văn Bình",
            },
            {"type": "paragraph", "text": "Tiểu thuyết cung đình [S1]."},
        ],
    }
    decoded, _, (names, _) = check_sources(
        creation_call(SOURCES), "docx", doc, validate_plan("docx", doc), []
    )
    assert names == ["Nguyễn Văn Bình"]
    assert decoded["blocks"][0]["text"].endswith("Nguyễn Văn Bình" + UNSOURCED_MARK)


def test_a_lookup_by_cell_reference_still_matches_the_marked_cells():
    sheet = {
        "title": "Bảng",
        "sheets": [
            {
                "name": "Sach",
                "header": True,
                "rows": [["Tên", "Tác giả"], ["A", "Nguyễn Văn Bình"]],
            },
            {
                "name": "TongHop",
                "rows": [["Nguyễn Văn Bình", "=COUNTIF(Sach!B2:B2,A1)"]],
            },
        ],
    }
    decoded, _, (_, marked) = check_sources(
        creation_call(SOURCES), "xlsx", sheet, validate_plan("xlsx", sheet), []
    )
    assert marked
    assert decoded["sheets"][0]["rows"][1][1] == decoded["sheets"][1]["rows"][0][0]


def test_a_name_from_an_attachment_of_the_turn_is_not_marked():
    call = creation_call(SOURCES)
    call.evidence = ("Attached file: sach.docx\n\nMắt biếc - Nguyễn Nhật Ánh".encode(),)
    doc = {
        "title": "x",
        "blocks": [{"type": "paragraph", "text": "Nguyễn Nhật Ánh viết."}],
    }
    _, _, (names, _) = check_sources(call, "md", doc, validate_plan("md", doc), [])
    assert not names


@pytest.mark.parametrize(
    "formula",
    [
        {"formula": '=COUNTIF(B2:B3,"Nguyễn Văn Bình")'},
        {"value": '=IF(B2="Nguyễn Văn Bình",1,0)'},
        '=IF(B2="Nguyen Van Binh",1,0)',
        '=COUNTIF(B2:B3,"*Bình*")',
    ],
)
def test_a_name_a_formula_uses_is_reported_but_not_marked(formula):
    # Review 2026-12-05: a marked cell made COUNTIF and IF stop matching it.
    sheet = {
        "title": "Bảng",
        "sheets": [
            {
                "name": "A",
                "rows": [["Tên", "Số"], ["Nguyễn Văn Bình", 1], ["Tổng", formula]],
            }
        ],
    }
    plan = validate_plan("xlsx", sheet)
    decoded, checked, (names, marked) = check_sources(
        creation_call(SOURCES), "xlsx", sheet, plan, []
    )
    assert names == ["Nguyễn Văn Bình"] and not marked
    assert decoded is sheet and checked is plan


@pytest.mark.asyncio
async def test_a_name_the_owner_typed_this_turn_is_not_marked():
    # Review 2026-12-05: routes.py gives the registry messages[:-1], so the current request
    # reached the check only through the turn's sources.
    messages = [
        {
            "role": "user",
            "content": "Tìm giá vàng hôm nay rồi tạo file Excel, người lập Lê Thị Hoa",
        }
    ]
    tools = ReadyTools(CREATE_TOOLS.values())
    registry = asked_registry(tools, "sheet.create_xlsx", conversation=messages[:-1])
    original = registry.execute

    async def execute(name, args):
        if name == "web.search":
            return SimpleNamespace(
                text="Giá vàng SJC 80 triệu", urls=("https://x.vn/a",)
            )
        return await original(name, args)

    registry.execute = execute
    inference = Scripted(
        [
            call("web.search", {"query": "giá vàng hôm nay"}),
            call(
                "sheet.create_xlsx", {"request": "Bảng giá vàng, người lập Lê Thị Hoa"}
            ),
            answer("Đã tạo."),
        ]
    )
    await AgentLoop(inference, registry).run(messages)
    creation = tools.calls[0][1]
    creation = replace(creation, sources=creation.given)
    paragraph = {
        "title": "x",
        "blocks": [{"type": "paragraph", "text": "Người lập: Lê Thị Hoa."}],
    }
    _, _, (names, _) = check_sources(
        creation, "md", paragraph, validate_plan("md", paragraph), []
    )
    assert not names


@pytest.mark.asyncio
async def test_the_loop_hands_the_turn_sources_to_the_creation_tool():
    tools = ReadyTools(CREATE_TOOLS.values())
    registry = asked_registry(tools, "sheet.create_xlsx")
    original = registry.execute

    async def execute(name, args):
        if name == "web.search":
            return SimpleNamespace(text=SOURCES[0], urls=("https://vansudia.net/a",))
        return await original(name, args)

    registry.execute = execute
    inference = Scripted(
        [
            call("web.search", {"query": "sách lịch sử"}),
            call("sheet.create_xlsx", {"request": "Bảng sách và tác giả"}),
            answer("Đã tạo."),
        ]
    )
    await AgentLoop(inference, registry).run(
        [{"role": "user", "content": "Tạo file Excel sách lịch sử và tác giả"}]
    )
    creation = tools.calls[0][1]
    source, owner = creation.given
    assert creation.read
    assert SOURCES[0] in source
    assert owner == "Tạo file Excel sách lịch sử và tác giả"


@pytest.mark.asyncio
async def test_a_creation_without_reads_carries_no_sources():
    tools = ReadyTools(CREATE_TOOLS.values())
    inference = Scripted(
        [call("sheet.create_xlsx", {"request": "Bảng chi tiêu"}), answer("Đã tạo.")]
    )
    await AgentLoop(inference, asked_registry(tools, "sheet.create_xlsx")).run(
        [{"role": "user", "content": "Tạo file Excel chi tiêu"}]
    )
    creation = tools.calls[0][1]
    # Only the owner's own words; the file check for a turn that read nothing.
    assert creation.given == ("Tạo file Excel chi tiêu",) and not creation.read


def test_legacy_d_and_percent_encoded_urls_count_as_sourced():
    # Review round 3: "Ðào" (U+00D0) and an encoded Wikipedia URL did not match.
    assert (
        unsourced_names(["Đào Duy Anh"], "Tác giả \u00d0ào Duy Anh (1904-1988)") == []
    )
    url = "https://vi.wikipedia.org/wiki/Nguy%E1%BB%85n_Huy_T%C6%B0%E1%BB%9Fng"
    assert unsourced_names(["Nguyễn Huy Tưởng"], url) == []


def test_turn_sources_reads_file_search_and_mcp_results():
    # Review round 3: file.search and MCP results were left out of the sources.
    history = [
        {"tool": "file.search", "state": "completed", "observation": "[F1] Tô Hoài"},
        {"tool": "mcp.notes.read", "state": "completed", "observation": "Ghi chú"},
        {"tool": "doc.create_docx", "state": "completed", "observation": "tệp"},
        {"tool": "calc", "state": "completed", "observation": "4"},
    ]
    assert turn_sources(history) == ("[F1] Tô Hoài", "Ghi chú")
    assert turn_sources(history[2:]) is None


def test_a_name_an_earlier_reply_gave_is_reported_but_not_marked():
    # Review round 3: earlier turns' read results are not kept, so a name an earlier reply
    # gave cannot be told from a remembered one; it is reported but not written as marked.
    call = creation_call(SOURCES)
    call.messages = (
        {"role": "user", "content": "Gợi ý sách lịch sử"},
        {"role": "assistant", "content": "Bí mật hậu cung - Nguyễn Huy Tưởng [S1]"},
        {"role": "user", "content": ""},
    )
    doc = {
        "title": "x",
        "blocks": [{"type": "paragraph", "text": "Nguyễn Huy Tưởng và Trần Văn Hùng."}],
    }
    decoded, _, (names, marked) = check_sources(
        call, "md", doc, validate_plan("md", doc), []
    )
    assert names == ["Nguyễn Huy Tưởng", "Trần Văn Hùng"]
    assert marked == ("Trần Văn Hùng",)
    assert decoded["blocks"][0]["text"] == (
        f"Nguyễn Huy Tưởng và Trần Văn Hùng{UNSOURCED_MARK}."
    )


@pytest.mark.asyncio
async def test_a_name_from_the_owner_memory_is_not_marked():
    # Review round 3: a name the owner saved in memory was marked.
    tools = ReadyTools(CREATE_TOOLS.values())
    registry = asked_registry(tools, "sheet.create_xlsx")
    original = registry.execute

    async def execute(name, args):
        if name == "web.search":
            return SimpleNamespace(
                text="Giá vàng SJC 80 triệu", urls=("https://x.vn/a",)
            )
        return await original(name, args)

    registry.execute = execute
    inference = Scripted(
        [
            call("web.search", {"query": "giá vàng"}),
            call("sheet.create_xlsx", {"request": "Bảng giá vàng, người lập là tôi"}),
            answer("Đã tạo."),
        ]
    )
    await AgentLoop(inference, registry).run(
        [
            {
                "role": "user",
                "content": "Tìm giá vàng rồi tạo file Excel, người lập là tôi",
            }
        ],
        memory="Tên tôi là Lê Thị Hoa",
    )
    creation = tools.calls[0][1]
    creation = replace(creation, sources=creation.given)
    doc = {
        "title": "x",
        "blocks": [{"type": "paragraph", "text": "Người lập: Lê Thị Hoa."}],
    }
    _, _, (names, _) = check_sources(creation, "md", doc, validate_plan("md", doc), [])
    assert not names


def test_a_reply_that_only_repeated_the_warning_does_not_hold_the_mark():
    # Review round 4: the turn-1 reply repeats the host's warning, so the name must stay
    # marked when a later turn writes it again.
    call = creation_call(SOURCES)
    call.messages = (
        {"role": "user", "content": "Gợi ý sách lịch sử rồi tạo file Word"},
        {
            "role": "assistant",
            "content": "Đã tạo tệp.\nTác giả Nguyễn Huy Tưởng chưa được nguồn xác nhận.",
        },
        {"role": "user", "content": ""},
    )
    doc = {
        "title": "x",
        "blocks": [{"type": "paragraph", "text": "Nguyễn Huy Tưởng viết."}],
    }
    _, _, (names, marked) = check_sources(call, "md", doc, validate_plan("md", doc), [])
    assert names == ["Nguyễn Huy Tưởng"] and marked == ("Nguyễn Huy Tưởng",)


def test_the_owner_system_message_counts_as_the_owner_words():
    # Review round 4: the conversation's system message is written by the owner.
    call = creation_call(SOURCES)
    call.messages = (
        {
            "role": "system",
            "content": "Tôi là Nguyễn Thị Mai Anh, trưởng phòng kế toán.",
        },
        {"role": "user", "content": ""},
    )
    doc = {
        "title": "x",
        "blocks": [{"type": "paragraph", "text": "Người lập: Nguyễn Thị Mai Anh"}],
    }
    _, _, (names, _) = check_sources(call, "md", doc, validate_plan("md", doc), [])
    assert not names


@pytest.mark.asyncio
async def test_a_name_from_the_selected_skill_is_not_marked():
    # Review round 4: a selected skill reaches the model like memory does.
    tools = ReadyTools(CREATE_TOOLS.values())
    registry = asked_registry(tools, "doc.create_docx")
    original = registry.execute

    async def execute(name, args):
        if name == "web.search":
            return SimpleNamespace(
                text="Giá vàng SJC 80 triệu", urls=("https://x.vn/a",)
            )
        return await original(name, args)

    registry.execute = execute
    inference = Scripted(
        [
            call("web.search", {"query": "giá vàng"}),
            call("doc.create_docx", {"request": "Báo cáo giá vàng theo mẫu"}),
            answer("Đã tạo."),
        ]
    )
    await AgentLoop(inference, registry).run(
        [{"role": "user", "content": "Tìm giá vàng rồi tạo báo cáo Word theo mẫu"}],
        skill=SimpleNamespace(instructions="Người ký: Trần Văn Bình"),
    )
    (source, owner) = tools.calls[0][1].given
    assert "Trần Văn Bình" in owner and "Tìm giá vàng" in owner


@pytest.mark.asyncio
async def test_a_name_from_aevra_md_is_the_owners_word():
    # ADR-207: the old default system message moves into AEVRA.md, so its names must stay
    # the owner's own words once they arrive as instructions instead of a system turn.
    tools = ReadyTools(CREATE_TOOLS.values())
    registry = asked_registry(tools, "doc.create_docx")
    original = registry.execute

    async def execute(name, args):
        if name == "web.search":
            return SimpleNamespace(
                text="Giá vàng SJC 80 triệu", urls=("https://x.vn/a",)
            )
        return await original(name, args)

    registry.execute = execute
    inference = Scripted(
        [
            call("web.search", {"query": "giá vàng"}),
            call("doc.create_docx", {"request": "Báo cáo giá vàng"}),
            answer("Đã tạo."),
        ]
    )
    await AgentLoop(inference, registry).run(
        [{"role": "user", "content": "Tìm giá vàng rồi tạo báo cáo Word"}],
        instructions="Tôi làm ở công ty Leiz Workspace; người ký: Trần Văn Bình",
    )
    (source, owner) = tools.calls[0][1].given
    assert "Trần Văn Bình" in owner and "Leiz Workspace" in owner


def test_a_sourced_name_before_a_capitalized_word_stays_sourced():
    # Review round 5: "Nguyễn Nhật Ánh Biography" was one unsourced candidate.
    allowed = (
        "Nguyễn Nhật Ánh is a writer. Nguyễn Du wrote Truyện Kiều. Nguyễn Văn Bình"
    )
    texts = ["Nguyễn Nhật Ánh Biography", "Nguyễn Du Tác Phẩm", "Nguyễn Văn Huyên Tác"]
    assert unsourced_names(texts, allowed) == ["Nguyễn Văn Huyên Tác"]


@pytest.mark.parametrize(
    "reply",
    [
        "Đã tạo.\nLưu ý: các tác giả sau chưa được nguồn xác nhận:\n- Nguyễn Huy Tưởng\n- Phan Huy Lê",
        "**Cần kiểm tra:**\n\n| Tác giả |\n|---|\n| Nguyễn Huy Tưởng |\n| Phan Huy Lê |",
        "Các tên chưa xác minh:\n1. Nguyễn Huy Tưởng\n2. Phan Huy Lê\nCảm ơn bạn.",
    ],
)
def test_a_warning_list_in_an_earlier_reply_does_not_hold_the_marks(reply):
    # Review round 5: a cue line followed by a bulleted list or table of names.
    call = creation_call(SOURCES)
    call.messages = (
        {"role": "user", "content": "Gợi ý sách"},
        {"role": "assistant", "content": reply},
        {"role": "user", "content": ""},
    )
    doc = {
        "title": "x",
        "blocks": [{"type": "paragraph", "text": "Nguyễn Huy Tưởng và Phan Huy Lê."}],
    }
    _, _, (names, marked) = check_sources(call, "md", doc, validate_plan("md", doc), [])
    assert names == ["Nguyễn Huy Tưởng", "Phan Huy Lê"] and marked == tuple(names)


@pytest.mark.parametrize(
    ("source", "name"),
    [
        ("[S1] Nhất Linh Nguyễn Tường Tam", "Nguyễn Tường Long"),
        ("Đạo diễn Nguyễn Nhật Minh", "Nguyễn Nhật Ánh"),
        ("Nguyễn Hiến Chương", "Nguyễn Hiến Lê"),
        ("Nguyễn Thị Minh Thái", "Nguyễn Thị Minh Khai"),
        ("Nguyễn Thị Thu Hà", "Nguyễn Thị Thu Huệ"),
    ],
)
def test_another_person_in_the_source_never_vouches_for_a_name(source, name):
    # Review round 6: a shared first two or three syllables covered a remembered author.
    assert unsourced_names([f"Tác giả {name}."], source) == [name]


@pytest.mark.parametrize(
    "reply",
    [
        "- Bí mật hậu cung – Nguyễn Huy Tưởng\n\nLưu ý: tên các tác giả trên chưa được nguồn xác nhận.",
        "Tác giả là Nguyễn Huy Tưởng.\n\nTên này chưa được xác minh.",
        "Nguyễn Huy Tưởng viết cuốn này; tên chưa được nguồn tìm kiếm xác nhận.",
    ],
)
def test_a_reply_with_a_warning_anywhere_vouches_for_no_name(reply):
    # Review round 6: the warning after a list, in another paragraph or reworded.
    call = creation_call(SOURCES)
    call.messages = (
        {"role": "user", "content": "Gợi ý sách"},
        {"role": "assistant", "content": reply},
        {"role": "user", "content": ""},
    )
    doc = {
        "title": "x",
        "blocks": [{"type": "paragraph", "text": "Nguyễn Huy Tưởng viết."}],
    }
    _, _, (_, marked) = check_sources(call, "md", doc, validate_plan("md", doc), [])
    assert marked == ("Nguyễn Huy Tưởng",)
