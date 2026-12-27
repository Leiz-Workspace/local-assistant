"""Check a file request the model wrote too long, stored images and a past date of issue (ADR-203 §35)."""

from datetime import date
from types import SimpleNamespace

import pytest

from apps.harness import document_tools
from src.application.services import plan_wording
from src.application.services.tool_registry import (
    CUT_NOTE,
    REQUEST_CHARS,
    ToolRegistry,
    cut_request,
)
from tests.test_agent_create_tools import ReadyTools, full_registry
from tests.test_o3_loop import (
    MESSAGES,
    Registry,
    answer_reply,
    core,
    o3_loop,
    tool_call,
)

__all__ = ["core"]
FIRE = "viet file word ke hoach phong chay chua chay"
DRAFT = "KẾ HOẠCH ĂN CHAY\n" + "- Mục cần làm trong tháng\n" * 200
TODAY = date(2026, 12, 26)


def turn(registry, asked):
    registry.memory_turn = SimpleNamespace(user_texts=(asked,), attachments=0)
    return registry


# --- a draft past the limit --------------------------------------------------------------------


@pytest.mark.parametrize("text", [DRAFT, "x" * 5000, "🙂" * 3000, "Tổ dân phố " * 600])
def test_a_cut_request_fits_and_says_so(text):
    cut = cut_request(text)
    assert len(cut.encode("utf-16-le")) // 2 <= REQUEST_CHARS
    assert cut.endswith(CUT_NOTE)
    assert text.startswith(cut.removesuffix(CUT_NOTE).rstrip())
    assert len(cut) > REQUEST_CHARS // 2 - len(CUT_NOTE)


@pytest.mark.asyncio
@pytest.mark.parametrize("asked", [FIRE, "Viết file word kế hoạch phòng cháy"])
async def test_an_over_long_draft_still_makes_the_file(asked):
    tools = ReadyTools({"docx"})
    registry = turn(full_registry(tools), asked)
    result = await registry.execute("doc.create_docx", {"request": DRAFT})
    assert result.text == "created docx"
    (made,) = [item for item in tools.calls[0] if hasattr(item, "argument")]
    assert made.argument.endswith(CUT_NOTE) and made.owner_text == asked


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool,kind,asked",
    [
        # A workbook's lines are its data, so none may be lost without a word.
        ("sheet.create_xlsx", "xlsx", "Tạo file excel thu chi"),
        # Nobody asked for a file, or for two.
        ("doc.create_docx", "docx", "Hôm nay trời đẹp"),
        ("doc.create_docx", "docx", "Tạo file word và file excel thu chi"),
    ],
)
async def test_another_over_long_request_is_refused(tool, kind, asked):
    tools = ReadyTools({kind})
    registry = turn(full_registry(tools), asked)
    with pytest.raises(ValueError, match="invalid_tool_args"):
        await registry.execute(tool, {"request": DRAFT})
    assert not tools.calls


@pytest.mark.asyncio
async def test_a_draft_with_a_control_character_is_refused():
    tools = ReadyTools({"docx"})
    with pytest.raises(ValueError, match="invalid_tool_args"):
        await turn(full_registry(tools), FIRE).execute(
            "doc.create_docx", {"request": "a\x00" + DRAFT}
        )


def test_the_long_draft_of_an_unaccented_line_gives_way_to_that_line():
    registry = turn(ToolRegistry.__new__(ToolRegistry), FIRE)
    heard = registry.heard_arguments("doc.create_docx", {"request": DRAFT})
    assert "phòng cháy chữa cháy" in heard["request"]


# --- the draft the user never saw --------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("fails", [False, True])
async def test_the_answer_step_does_not_read_the_unseen_draft(core, fails):
    """Live: "tôi đã cung cấp nội dung tại các câu trả lời trước đó"; there was no such answer."""

    class Creates(Registry):
        async def execute(self, name, args):
            result = await super().execute(name, args)
            if fails:
                raise RuntimeError("office")
            return result

    core["replies"] += [
        answer_reply("BẢN NHÁP DÀI"),
        {
            "finish_reason": "tool_calls",
            "message": {
                "content": "",
                "tool_calls": [tool_call(1, name="doc.create_docx")],
            },
        },
        answer_reply("Xong."),
    ]
    registry = Creates(core["executed"], effect="A", names=("doc.create_docx",))
    result = await o3_loop(core["inference"], registry, text_with_calls="continue").run(
        MESSAGES
    )
    # After a failed file the answer always says that there is none (ADR-233).
    assert result.answer.startswith("Xong.") and len(core["executed"]) == 1
    assert ("chưa tạo được tệp Word" in result.answer) is fails
    drafted, answered = (str(body["messages"]) for body in core["bodies"][1:3])
    # The call is written with the draft at hand; the answer only sees the call and its result.
    assert "BẢN NHÁP DÀI" in drafted and "Chưa có tệp nào được tạo" in drafted
    assert "BẢN NHÁP DÀI" not in answered and "Chưa có tệp nào" not in answered
    assert "doc.create_docx" in answered and MESSAGES[-1]["content"] in answered


# --- stored images only on the user's own request ----------------------------------------------


@pytest.mark.parametrize(
    "asked,earlier,wanted",
    [
        (FIRE, [], False),
        ("Viết file word kế hoạch phòng cháy chữa cháy", [], False),
        ("Viết file word kế hoạch phòng cháy kèm ảnh", [], True),
        ("viet file word gioi thieu quan kem hinh anh ly ca phe", [], True),
        ("viet file word gioi thieu quan, chen anh vua tao", [], True),
        ("viet file word bao cao tinh hinh khu pho", [], False),
        ("viet file word giup anh thu moi hop", [], False),
        # A reply that asks for no file is read with the message before it.
        ("đúng rồi, làm đi", ["Viết file word giới thiệu quán kèm ảnh"], True),
        ("đúng rồi, làm đi", ["Viết file word nội quy"], False),
        # An older picture is not for this file.
        (FIRE, ["Vẽ ảnh ly cà phê"], False),
    ],
)
def test_images_are_offered_only_when_the_user_asks(asked, earlier, wanted):
    messages = [{"role": "user", "content": text} for text in earlier]
    call = SimpleNamespace(
        owner_text=asked,
        argument="Kế hoạch có hình ảnh minh họa",
        messages=[*messages, {"role": "user", "content": ""}],
    )
    assert document_tools.wants_image(call) is wanted


def test_a_typed_command_keeps_its_own_words():
    call = SimpleNamespace(owner_text="", argument="nội quy kèm ảnh", messages=())
    assert document_tools.wants_image(call)


# --- a date of issue before today --------------------------------------------------------------


def paragraphs(*texts):
    return [{"type": "paragraph", "text": text} for text in texts]


@pytest.mark.parametrize(
    "text,right",
    [
        ("Ngày 20 tháng 12 năm 2026", "Ngày …… tháng …… năm 2026"),
        ("*Hà Nội, ngày 20/12/2024*", "*Hà Nội, ngày ……/……/2026*"),
        (
            "Trân trọng!\nHà Nội, ngày 1 tháng 3 năm 2025.",
            "Trân trọng!\nHà Nội, ngày …… tháng …… năm 2026.",
        ),
    ],
)
def test_a_past_date_of_issue_is_open(text, right):
    blocks = paragraphs("Kính gửi các hộ dân", text)
    shown = plan_wording.open_past_date(blocks, "viết thông báo", TODAY)
    assert [block["text"] for block in shown] == ["Kính gửi các hộ dân", right]
    assert blocks[1]["text"] == text


@pytest.mark.parametrize(
    "texts,source",
    [
        (["Ngày 26 tháng 12 năm 2026"], ""),
        (["Ngày 28 tháng 12 năm 2026"], ""),
        (["Ngày 20 tháng 12 năm 2026"], "thông báo ký ngày 20/12"),
        (["Chủ nhật, ngày 20 tháng 12 năm 2026"], ""),
        (["Họp ngày 20 tháng 12 năm 2026 tại trụ sở"], ""),
        (["Thời gian: ngày 20/12/2026"], ""),
        (["Ngày 30 tháng 4 năm 1975", "Ngày 2 tháng 7 năm 1976"], ""),
        (["Ngày 31 tháng 2 năm 2026"], ""),
    ],
)
def test_another_date_stays(texts, source):
    blocks = paragraphs(*texts)
    assert plan_wording.open_past_date(blocks, source, TODAY) == blocks


def test_other_blocks_are_left_alone():
    blocks = [{"type": "table", "header": ["A"], "rows": [["Ngày 20/12/2026"]]}]
    assert plan_wording.open_past_date(blocks, "", TODAY) == blocks


# --- a table of the document is not a note to its author ---------------------------------------


def risk(header, title):
    return [
        {"type": "heading", "level": 2, "text": title},
        {
            "type": "table",
            "header": ["Khu vực", header],
            "rows": [
                ["Văn phòng", "Cần kiểm tra số lượng bình chữa cháy và vị trí đặt."],
                ["Kho hàng", "Cần kiểm tra"],
            ],
        },
    ]


@pytest.mark.parametrize(
    "header,title,kept",
    [
        ("Ghi chú", "III. ĐÁNH GIÁ RỦI RO", True),
        ("Nội dung cần kiểm tra", "Phụ lục", False),
        ("Trạng thái", "Thông tin cần bổ sung", False),
    ],
)
def test_only_a_table_that_says_so_is_for_the_author(header, title, kept):
    start = paragraphs("Kế hoạch này áp dụng cho toàn cơ quan.")
    blocks = start + risk(header, title)
    shown = plan_wording.without_author_blocks(blocks, "viết kế hoạch phòng cháy")
    assert shown == (blocks if kept else start)
