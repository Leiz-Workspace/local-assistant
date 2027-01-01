"""The text of the chat goes into a Word file word for word (ADR-253)."""

import asyncio
import json

from apps.harness import chat_text_file as made
from src.application.services.office_plan_contract import validate_plan

ANSWER = """Dưới đây là mẫu thông báo:

---

**CỘNG HÒA XÃ HỘI CHỦ NGHĨA VIỆT NAM**
**Độc lập – Tự do – Hạnh phúc**

### **THÔNG BÁO**
**V/v tiêm phòng dại cho chó, mèo**

Kính gửi: Toàn thể người dân khu phố 5

- **Thời gian:** Sáng thứ Bảy, ngày 02 tháng 01 năm 2027
- **Địa điểm:** Nhà văn hóa khu phố 5

1. Mang theo sổ tiêm.
2. Rọ mõm cho chó.

| STT | Họ và tên | Nhiệm vụ |
|:---:|:---|---|
| 1 | ... | Ghi danh |

*(Ký, ghi rõ họ tên)*

---

Bạn có thể bổ sung số điện thoại liên hệ."""


class Reader:
    """CORE with one answer; it keeps what it was asked."""

    def __init__(self, **answer):
        self.answer, self.asked = answer, []

    async def plan(self, messages, schema, **limits):
        self.asked.append(messages[0]["content"])
        return json.dumps(self.answer), None


def wanted(reader, text, written=ANSWER):
    return asyncio.run(made.wanted(reader, text, written))


def test_the_file_has_every_word_of_the_document_and_no_mark():
    lines = [line for line in ANSWER.splitlines() if line.strip()]
    reader = Reader(
        words="", wants="give_text_as_file", first=3, last=15, title="Thông báo"
    )
    title, kept = wanted(reader, "File đâu, gửi lại đi")
    assert title == "Thông báo" and kept == lines[2:15]
    blocks = made.blocks_of(kept)
    validate_plan("docx", dict(title=title, blocks=blocks))
    kinds = [block["type"] for block in blocks]
    assert kinds == [
        *["paragraph"] * 2,
        "heading",
        *["paragraph"] * 2,
        "list",
        "list",
        "table",
        "paragraph",
    ]
    assert blocks[0]["align"] == blocks[3]["align"] == "center" and blocks[0]["bold"]
    assert blocks[4]["align"] == "left" and not blocks[4]["bold"]
    assert blocks[5]["items"][0] == "Thời gian: Sáng thứ Bảy, ngày 02 tháng 01 năm 2027"
    assert blocks[6]["ordered"] and len(blocks[6]["items"]) == 2
    assert blocks[7]["header"] == ["STT", "Họ và tên", "Nhiệm vụ"]
    assert blocks[7]["rows"] == [["1", "...", "Ghi danh"]] and blocks[8]["italic"]
    assert "*" not in json.dumps(blocks) and "#" not in json.dumps(blocks)


def test_core_is_asked_only_when_the_message_speaks_of_a_file():
    reader = Reader(words="", wants="answer", first=1, last=2, title="")
    assert wanted(reader, "Đổi sang buổi chiều") is None
    assert wanted(reader, "File đâu", "Chào bạn!") is None
    assert wanted(reader, "File đâu", None) is None and not reader.asked
    assert wanted(reader, "làm file word về chuyện khác") is None and reader.asked


def test_core_knows_the_files_the_user_sent():
    # "Trang 12 của tệp là giấy gì?" gave a Word file of the last answer (2026-12-31).
    reader = Reader(words="", wants="answer", first=1, last=2, title="")
    ask = made.wanted(reader, "Trang 12 của tệp là giấy gì?", ANSWER, ["ho-so.pdf"])
    assert asyncio.run(ask) is None
    data = json.loads(reader.asked[0].rsplit("\n", 1)[1])
    assert data["user_sent_files"] == ["ho-so.pdf"]
    wanted(reader, "File đâu, gửi lại đi")
    assert json.loads(reader.asked[1].rsplit("\n", 1)[1])["user_sent_files"] == []


def test_lines_that_make_no_sense_give_the_whole_text():
    reader = Reader(
        words="", wants="give_text_as_file", first=9, last=2, title="  Thông   báo "
    )
    title, kept = wanted(reader, "cho mình tải về với")
    assert title == "Thông báo" and kept[0].startswith("Dưới đây")


def test_a_file_that_can_not_be_made_leaves_the_turn_to_the_tool():
    class Office:
        async def create(self, *_):
            raise RuntimeError("down")

    class Tools:
        office = Office()

    reader = Reader(
        words="", wants="give_text_as_file", first=3, last=15, title="Thông báo"
    )
    asked = made.made(Tools(), "owner", reader, "File đâu", ANSWER)
    assert asyncio.run(asked) is None


def test_the_file_is_named_after_its_own_title():
    def named(*lines):
        return made.own_title(made.blocks_of(lines))

    state = "**CỘNG HÒA XÃ HỘI CHỦ NGHĨA VIỆT NAM**"
    assert named(state, "### **THÔNG BÁO**", "**V/v Tiêm phòng dại**", "Kính gửi") == (
        "Thông báo tiêm phòng dại"
    )
    assert (
        named("**ĐƠN XIN NGHỈ PHÉP**", "Kính gửi: Ban giám đốc") == "Đơn xin nghỉ phép"
    )
    assert named("Kính gửi: Ban giám đốc", "**THÔNG BÁO**") == ""
