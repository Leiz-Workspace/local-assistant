"""The host compares a created file's person names with the turn's sources (owner 2026-12-05).

Live 2026-12-05: a "sách hay" workbook paired books found by web.search with authors the
model remembered ("Bí mật hậu cung" – Nguyễn Huy Tưởng); no search result named them. A
name of the file that neither the turn's source text nor the user's words contain is told to
the user in the answer; the file itself carries no mark.
"""

import re
from dataclasses import replace
from datetime import date
from types import SimpleNamespace
from uuid import uuid4

import pytest

from apps.harness import document_tools, knowledge
from apps.harness.chat_tools import ToolCall
from apps.harness.document_tools import creation_text, unsourced_people
from src.application.services.agent_loop import AgentLoop, turn_sources
from src.application.services.office_plan_contract import (
    content_texts,
    map_content,
    validate_plan,
)
from src.application.services.plan_review import UNSOURCED_PEOPLE, unsourced_lines
from src.application.services.source_check import (
    folded,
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
    assert content_texts("csv", {"rows": [["a", 1]], "header": ["h"]}) == ["h", "a"]


def asked_registry(tools, name, **options):
    """A registry whose message asks for this one file, so the loop does not ask for more."""
    creation = replace(ALL_ON, requested=frozenset({name}))
    return full_registry(tools, creation=creation, **options)


def creation_call(
    given, user="Tạo file Excel 3 cuốn sách lịch sử và tác giả", kind="md"
):
    """A creation call of a turn that read ``given``; None for a turn that read nothing."""
    return ToolCall(
        kind,
        user,
        given=(*(given or ()), user),
        read=given is not None,
        owner_text=user,
        messages=({"role": "user", "content": ""},),
    )


def unsourced(call, plan, kind="md"):
    """The names of one plan the check reports."""
    return unsourced_people(call, content_texts(kind, plan))


def paragraph(text):
    """A document of one paragraph."""
    return {"title": "x", "blocks": [{"type": "paragraph", "text": text}]}


def test_authors_no_source_names_are_reported():
    assert unsourced(creation_call(SOURCES), BOOKS, "xlsx") == ["Nguyễn Huy Tưởng"]


@pytest.mark.parametrize(
    "user",
    [
        "Thêm Nguyễn Huy Tưởng vào danh sách",
        # The people of a story or an exercise are made up on purpose.
        "Viết câu chuyện về một nhà sử học",
        "Lập bảng ví dụ về tác giả",
    ],
)
def test_a_name_the_user_gave_or_asked_to_make_up_is_left_alone(user):
    assert unsourced(creation_call(SOURCES, user), BOOKS, "xlsx") == []


def test_a_turn_without_reads_or_a_slash_command_is_not_checked():
    assert unsourced(creation_call(None), BOOKS, "xlsx") == []


def test_a_failed_read_leaves_every_name_unsourced():
    names = unsourced(creation_call(()), BOOKS, "xlsx")
    assert names == ["Phùng Văn Khai", "Hoàng Cao Khải", "Nguyễn Huy Tưởng"]


@pytest.mark.parametrize("kind", ["xlsx", "docx", "pptx"])
def test_the_checked_plan_tells_the_names_and_keeps_the_file_clean(kind):
    decoded = {
        "xlsx": BOOKS,
        "docx": paragraph("Cuốn này của Nguyễn Huy Tưởng, bản in của Phùng Văn Khai."),
        "pptx": {
            "title": "Sách",
            "slides": [
                {
                    "layout": "bullets",
                    "title": "Tác giả",
                    "bullets": ["Nguyễn Huy Tưởng", "Phùng Văn Khai"],
                }
            ],
        },
    }[kind]
    plan = validate_plan(kind, decoded)
    today = date(2026, 12, 30)
    call = creation_call(SOURCES, kind=kind)
    told = document_tools.reviewed(call, kind, decoded, plan, today)["review"]
    (line,) = [line for line in told if "Nguyễn Huy Tưởng" in line]
    assert line == f"{UNSOURCED_PEOPLE}bạn kiểm tra lại: “Nguyễn Huy Tưởng”."
    assert "kiểm tra" not in "\n".join(content_texts(kind, decoded))
    quiet = document_tools.reviewed(
        creation_call(None, kind=kind), kind, decoded, plan, today
    )
    assert UNSOURCED_PEOPLE not in "\n".join(quiet.get("review", ()))


def test_a_stand_in_beside_an_unsourced_name_is_still_told():
    # The name check skips "Nguyễn Văn A"; the check for made-up people finds it.
    decoded = paragraph("Liên hệ: Nguyễn Văn A")
    decoded["blocks"].append({"type": "paragraph", "text": "Ông Trần Văn Hùng"})
    plan = validate_plan("docx", decoded)
    told = document_tools.reviewed(
        creation_call(SOURCES, kind="docx"), "docx", decoded, plan, date(2026, 12, 30)
    )["review"]
    about = [line for line in told if "Nguyễn Văn A" in line]
    assert about and "Trần Văn Hùng" not in about[0]
    assert sum("Trần Văn Hùng" in line for line in told) == 1


def test_a_templated_file_tells_the_names_in_its_own_answer():
    plan = {"title": "x", "review": ["a"], "told": {"template": "t", "text": "Xong."}}
    call, texts = creation_call(SOURCES), ["Theo Nguyễn Huy Tưởng thì đúng."]
    named = document_tools.with_named_people(call, plan, texts)
    (line,) = unsourced_lines(["Nguyễn Huy Tưởng"])
    assert named["review"] == ["a", line]
    assert named["told"] == {"template": "t", "text": f"Xong.\n\n{line}"}
    assert plan["review"] == ["a"] and plan["told"]["text"] == "Xong."
    assert document_tools.with_named_people(call, plan, ["Phùng Văn Khai"]) is plan


def test_the_observation_and_the_answer_name_the_unsourced_people():
    names = ["Nguyễn Huy Tưởng", "Trần Văn Hùng"]
    plan = {**validate_plan("xlsx", BOOKS), "review": unsourced_lines(names)}
    row = {
        "id": str(uuid4()),
        "name": "sach.xlsx",
        "media_type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "size": 10,
        "sha256": "0" * 64,
    }
    text, _, _ = creation_text("xlsx", row, plan)
    (line,) = unsourced_lines(names)
    assert line in text.split("\n")
    # Naming the author is not a warning; the host adds the line itself.
    silent = "Đã tạo bảng, có Nguyễn Huy Tưởng và Trần Văn Hùng."
    assert knowledge.with_notes(silent, text) == f"{silent}\n\n{line}"
    warned = "Nguyễn Huy Tưởng và Trần Văn Hùng chưa được nguồn xác nhận."
    assert knowledge.with_notes(warned, text) is None
    partly = "Nguyễn Huy Tưởng chưa được nguồn xác nhận."
    assert knowledge.with_notes(partly, text).endswith(line)


@pytest.mark.parametrize(
    ("ask", "checked"),
    [
        ("Tra web rồi làm slide có ảnh minh họa về nhà văn", True),
        ("Tìm trên web 3 cuốn truyện hay rồi lập bảng csv", True),
        ("Tìm trên web rồi viết file Word giới thiệu truyện hay", True),
        ("Tra web về triều Trần rồi viết một truyện ngắn lịch sử", False),
        ("Tra web rồi soạn cho tôi một câu chuyện lịch sử", False),
        ("Tra web rồi lập bảng ví dụ về tác giả", False),
        ("Tra web rồi lập danh sách đơn vị dự thầu và người đại diện", True),
        ("Tìm bảng giá gia sư toán lớp 9 rồi làm file Excel", True),
        ("Tra web viết báo cáo về xã Minh Hòa", True),
        ("Tra web rồi viết bài phân tích truyện Kiều", True),
        ("Tra web, soạn giáo án bài truyện ngắn Làng", True),
        ("tra web roi viet mot truyen ngan", False),
        ("tra web roi lap danh sach tac gia", True),
    ],
)
def test_only_a_request_for_made_up_people_leaves_the_names_alone(ask, checked):
    names = unsourced(creation_call(SOURCES, ask), BOOKS, "xlsx")
    assert names == (["Nguyễn Huy Tưởng"] if checked else [])


def test_a_place_named_after_a_person_is_not_a_person():
    texts = [
        "Địa chỉ: 12 Trần Hưng Đạo, quận 1",
        "Số 45/3A Trần Hưng Đạo",
        "Đường Nguyễn Thị Minh Khai đông xe",
        "Địa chỉ: 7 Lê Hồng Phong",
        "Phố Trần Quốc Toản",
        "Trường THPT Lê Hồng Phong",
        "Phí Bảo Hiểm",
        "Tăng Thu Nhập",
        "Từ Thanh Hóa đến Hà Nội",
    ]
    assert unsourced_names(texts, "Thời tiết hôm nay") == []
    people = [
        "Năm 1945 Nguyễn Huy Tưởng viết cuốn này",
        "Phố cổ do Trần Văn Hùng vẽ",
        "1. Lê Hồng Phong",
        "Nhóm 1 Lê Minh Tuấn, học sinh giỏi",
        "Thủ quỹ Nguyễn Thị Lan",
        "Chủ tịch xã Nguyễn Văn Bình",
        "Yêu cầu Trần Quốc Hùng nộp báo cáo",
        "Nhà trường Đặng Quốc Bảo",
        "Nghệ sĩ đường phố Bùi Văn Nam",
    ]
    assert unsourced_names(people, "Thời tiết hôm nay") == [
        "Nguyễn Huy Tưởng",
        "Trần Văn Hùng",
        "Lê Hồng Phong",
        "Lê Minh Tuấn",
        "Nguyễn Thị Lan",
        "Nguyễn Văn Bình",
        "Trần Quốc Hùng",
        "Đặng Quốc Bảo",
        "Bùi Văn Nam",
    ]


def test_the_titles_of_a_deck_are_checked():
    decoded = {
        "title": "Tác giả Nguyễn Huy Tưởng",
        "slides": [
            {
                "layout": "bullets",
                "title": "Trần Văn Hùng",
                "bullets": ["Nhà văn", "Nhà báo"],
            }
        ],
    }
    plan = validate_plan("pptx", decoded)
    call = creation_call(SOURCES, "Tra web rồi làm slide về nhà văn", kind="pptx")
    told = document_tools.reviewed(call, "pptx", decoded, plan, date(2026, 12, 30))
    (line,) = [x for x in told["review"] if x.startswith(UNSOURCED_PEOPLE)]
    assert "“Nguyễn Huy Tưởng”; “Trần Văn Hùng”" in line


def test_a_person_in_charge_is_told_once():
    decoded = {
        "title": "Kế hoạch",
        "blocks": [
            {
                "type": "table",
                "header": ["Việc", "Người phụ trách"],
                "rows": [["Mua vé", "Trần Văn Hùng"], ["Dọn dẹp", "Nhóm hậu cần"]],
            }
        ],
    }
    plan = validate_plan("docx", decoded)
    call = creation_call(SOURCES, "Tra giá vé rồi lập kế hoạch đi chơi", kind="docx")
    told = document_tools.reviewed(call, "docx", decoded, plan, date(2026, 12, 30))
    assert sum("Trần Văn Hùng" in line for line in told["review"]) == 1
    assert any("Nhóm hậu cần" in line for line in told["review"])


@pytest.mark.parametrize(
    ("answer", "added"),
    [
        ("Đã tạo bảng, có Nguyễn Huy Tưởng. Giá bán cần kiểm tra lại.", True),
        ("Có Nguyễn Huy Tưởng.\nGiá bán cần kiểm tra lại.", True),
        ("Nguyễn Huy Tưởng có trong nguồn, không cần kiểm tra lại.", True),
        ("Nguyễn Huy Tưởng chưa có nguồn xác nhận.", False),
    ],
)
def test_a_warning_about_something_else_does_not_hide_the_names(answer, added):
    (line,) = unsourced_lines(["Nguyễn Huy Tưởng"])
    shown = knowledge.with_notes(answer, line)
    assert shown == (f"{answer}\n\n{line}" if added else None)


def test_a_long_list_of_names_is_cut_with_its_count():
    names = [f"Trần Văn Hùng {number}" for number in range(40)]
    (line,) = unsourced_lines(names)
    assert line.count("“") < 40 and re.search(r" và \d+ tên khác\.$", line)
    assert unsourced_lines([]) == []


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


def test_a_name_from_an_attachment_of_the_turn_is_not_reported():
    call = creation_call(SOURCES)
    call.evidence = ("Attached file: sach.docx\n\nMắt biếc - Nguyễn Nhật Ánh".encode(),)
    doc = {
        "title": "x",
        "blocks": [{"type": "paragraph", "text": "Nguyễn Nhật Ánh viết."}],
    }
    names = unsourced(call, doc)
    assert not names


@pytest.mark.asyncio
async def test_a_name_the_owner_typed_this_turn_is_not_reported():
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
    paragraph = {
        "title": "x",
        "blocks": [{"type": "paragraph", "text": "Người lập: Lê Thị Hoa."}],
    }
    names = unsourced(creation, paragraph)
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


def test_a_name_an_earlier_reply_gave_is_not_reported():
    # Earlier turns' read results are not kept; a reply that warned of nothing vouches.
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
    names = unsourced(call, doc)
    assert names == ["Trần Văn Hùng"]


@pytest.mark.asyncio
async def test_a_name_from_the_owner_memory_is_not_reported():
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
    doc = {
        "title": "x",
        "blocks": [{"type": "paragraph", "text": "Người lập: Lê Thị Hoa."}],
    }
    names = unsourced(creation, doc)
    assert not names


def test_a_reply_that_only_repeated_the_warning_vouches_for_no_name():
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
    names = unsourced(call, doc)
    assert names == ["Nguyễn Huy Tưởng"]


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
    names = unsourced(call, doc)
    assert not names


@pytest.mark.asyncio
async def test_a_name_from_the_selected_skill_is_not_reported():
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
def test_a_warning_list_in_an_earlier_reply_vouches_for_no_name(reply):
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
    names = unsourced(call, doc)
    assert names == ["Nguyễn Huy Tưởng", "Phan Huy Lê"]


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
    names = unsourced(call, doc)
    assert names == ["Nguyễn Huy Tưởng"]
